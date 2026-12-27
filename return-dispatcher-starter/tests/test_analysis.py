from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from return_dispatcher import create_app
from return_dispatcher.context import build_context
from return_dispatcher.db import TABLES, get_db, initialize_database
from return_dispatcher.errors import AnalysisError
from return_dispatcher.model_client import ModelSettings, complete
from return_dispatcher.validation import parse_result


def result_for(context, route="NEED_MORE_INFORMATION", rule="P-2"):
    return {
        "case_id": context["case"]["case_id"], "route": route, "rationale": "Тестовое обоснование.",
        "facts": [{"text": "Тестовый факт.", "sources": ["/case/letter"]}],
        "applied_rules": [{"rule_id": rule, "explanation": "Тестовое применение правила."}],
        "missing_information": ["Тестовое сведение"] if route == "NEED_MORE_INFORMATION" else [],
        "questions": ["Тестовый вопрос?"] if route == "NEED_MORE_INFORMATION" else [],
        "uncertainties": [], "escalation_reason": "Тестовая передача." if route == "MANUAL_REVIEW" else None,
        "related_history": [], "customer_draft_md": "# Клиент\nТестовый черновик.",
        "manager_draft_md": "# Менеджер\nТестовая заметка.",
    }


class ModelClientTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "YANDEX_API_KEY": "fake-test-secret", "YANDEX_FOLDER_ID": "test-folder",
            "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt-5.1/latest",
            "YANDEX_BASE_URL": "https://ai.api.cloud.yandex.net/v1",
            "YANDEX_TEMPERATURE": "0.3", "YANDEX_MAX_TOKENS": "4000", "YANDEX_TIMEOUT": "60",
        }
        self.settings = ModelSettings.from_config(self.config)
        self.opener_patch = patch("return_dispatcher.model_client.build_opener")
        self.opener = self.opener_patch.start().return_value
        self.addCleanup(self.opener_patch.stop)
        self.sleep_patch = patch("return_dispatcher.model_client.time.sleep")
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def response(self, **choice_changes):
        choice = {"finish_reason": "stop", "message": {"role": "assistant", "content": '{"test":true}'}}
        choice.update(choice_changes)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"choices": [choice]}).encode()
        return response

    def http_error(self, status):
        return HTTPError("https://ai.api.cloud.yandex.net/v1/chat/completions", status,
                         "fake-test-secret provider body", {}, BytesIO(b"fake-test-secret"))

    def test_request_uses_configured_yandex_credentials_and_json(self):
        self.opener.open.return_value = self.response()
        self.assertEqual(complete([{"role": "user", "content": "test"}], self.settings), '{"test":true}')
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://ai.api.cloud.yandex.net/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Api-Key fake-test-secret")
        body = json.loads(request.data)
        self.assertEqual(body["model"], self.settings.model_uri)
        self.assertFalse(body["stream"])
        self.assertNotIn("tools", body)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertNotIn(self.settings.api_key, repr(self.settings))

    def test_retry_transient_http_errors_then_success(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                self.opener.open.reset_mock()
                self.sleep.reset_mock()
                self.opener.open.side_effect = [self.http_error(status), self.http_error(status), self.response()]
                self.assertEqual(complete([], self.settings), '{"test":true}')
                self.assertEqual(self.opener.open.call_count, 3)
                self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [0.5, 1.0])

    def test_retry_timeouts_is_bounded(self):
        for exception in (TimeoutError(), URLError(TimeoutError())):
            with self.subTest(exception=type(exception).__name__):
                self.opener.open.reset_mock()
                self.opener.open.side_effect = exception
                with self.assertRaises(AnalysisError) as raised:
                    complete([], self.settings)
                self.assertEqual(raised.exception.code, "MODEL_TIMEOUT")
                self.assertEqual(self.opener.open.call_count, 3)

    def test_other_http_and_connection_errors_are_not_retried(self):
        for status in (400, 401, 403, 404, 429, 501):
            with self.subTest(status=status):
                self.opener.open.reset_mock()
                self.opener.open.side_effect = self.http_error(status)
                with self.assertRaises(AnalysisError) as raised:
                    complete([], self.settings)
                self.assertEqual(self.opener.open.call_count, 1)
                self.assertNotIn(self.settings.api_key, str(raised.exception))
        self.opener.open.reset_mock()
        self.opener.open.side_effect = URLError("fake-test-secret")
        with self.assertRaises(AnalysisError) as raised:
            complete([], self.settings)
        self.assertEqual(raised.exception.code, "MODEL_CONNECTION_ERROR")
        self.assertEqual(self.opener.open.call_count, 1)

    def test_exhausted_transient_status_is_reported_safely(self):
        self.opener.open.side_effect = [self.http_error(503) for _ in range(3)]
        with self.assertRaises(AnalysisError) as raised:
            complete([], self.settings)
        self.assertEqual(raised.exception.code, "MODEL_API_ERROR")
        self.assertEqual(self.opener.open.call_count, 3)
        self.assertNotIn(self.settings.api_key, str(raised.exception))

    def test_truncated_tool_and_filtered_replies_are_not_results(self):
        for changes, code in (
            ({"finish_reason": "length"}, "MODEL_OUTPUT_TRUNCATED"),
            ({"finish_reason": "content_filter"}, "MODEL_RESPONSE_INVALID"),
            ({"message": {"role": "assistant", "content": "{}", "tool_calls": [{}]}}, "MODEL_RESPONSE_INVALID"),
            ({"message": {"role": "user", "content": "{}"}}, "MODEL_RESPONSE_INVALID"),
            ({"message": {"role": "assistant", "content": None}}, "MODEL_RESPONSE_INVALID"),
        ):
            with self.subTest(changes=changes):
                self.opener.open.reset_mock()
                self.opener.open.return_value = self.response(**changes)
                with self.assertRaises(AnalysisError) as raised:
                    complete([], self.settings)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(self.opener.open.call_count, 1)

    def test_bad_configuration_does_not_reach_network(self):
        for key, value in (("YANDEX_API_KEY", ""), ("YANDEX_BASE_URL", "https://example.org"),
                           ("YANDEX_TEMPERATURE", "nan"), ("YANDEX_MAX_TOKENS", "0"),
                           ("YANDEX_TIMEOUT", "invalid")):
            with self.subTest(key=key), self.assertRaises(AnalysisError):
                ModelSettings.from_config({**self.config, key: value})
        self.opener.open.assert_not_called()


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {
            "TESTING": True, "DATABASE": self.root / "test.sqlite3",
            "YANDEX_API_KEY": "fake-test-secret", "YANDEX_FOLDER_ID": "test-folder",
            "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt-5.1/latest",
        }
        self.app = create_app(self.config)
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        initialize_database()
        self.db = get_db()
        self.client = self.app.test_client()

    def table(self, table):
        return [dict(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def protected_snapshot(self):
        return {table: self.table(table) for table in ("orders", "order_items", "cases", "return_history", "manager_decisions")}

    def test_success_versions_and_reopening_preserve_history_and_status(self):
        before = self.protected_snapshot()
        context = build_context("RC-6003")
        answer = result_for(context)
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps(answer)) as call:
            first = self.client.post("/api/cases/RC-6003/analyze")
            second = self.client.post("/api/cases/RC-6003/analyze", json={})
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(call.call_count, 2)
        self.assertNotEqual(first.get_json()["analysis"]["id"], second.get_json()["analysis"]["id"])
        self.assertEqual(self.protected_snapshot(), before)
        other = create_app(self.config).test_client()
        versions = other.get("/api/cases/RC-6003/analyses").get_json()["analyses"]
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0], second.get_json()["analysis"])
        for name in ("customer_draft_md", "manager_draft_md"):
            self.assertEqual(versions[0][name], answer[name])
        card = other.get("/api/cases/RC-6003").get_json()
        self.assertEqual(card["agent_result"], versions[0])
        self.assertIsNone(card["manager_decision"])
        events = self.table("audit_log")
        self.assertEqual([row["event_type"] for row in events], ["ANALYSIS_STARTED", "ANALYSIS_SUCCEEDED"] * 2)
        self.assertEqual(events[-1]["agent_result_id"], versions[0]["id"])
        self.assertNotIn(self.config["YANDEX_API_KEY"], json.dumps(events))

    def test_failures_keep_previous_result_and_do_not_echo_model_errors(self):
        context = build_context("RC-6003")
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps(result_for(context))):
            self.assertEqual(self.client.post("/api/cases/RC-6003/analyze").status_code, 200)
        before = self.protected_snapshot()
        original = self.table("agent_results")
        for value, code in (
            ("not JSON", "OUTPUT_JSON_INVALID"),
            ("```json\n{}\n```", "OUTPUT_JSON_INVALID"),
            ('{"case_id":"RC-6003","case_id":"OTHER"}', "OUTPUT_JSON_INVALID"),
            ('{"test": NaN}', "OUTPUT_JSON_INVALID"),
            ("{}", "OUTPUT_SCHEMA_INVALID"),
            (json.dumps({"case_id": "RC-6003", "error": {"code": "ANALYSIS_FAILED", "message": "do not echo provider internals"}}), "AGENT_ANALYSIS_FAILED"),
        ):
            with self.subTest(code=code):
                with patch("return_dispatcher.analysis.complete", return_value=value):
                    response = self.client.post("/api/cases/RC-6003/analyze")
                self.assertEqual(response.get_json()["error"]["code"], code)
                self.assertNotIn("do not echo", response.get_data(as_text=True))
                self.assertEqual(self.table("agent_results"), original)
                self.assertEqual(self.protected_snapshot(), before)
        self.assertNotIn("do not echo", json.dumps(self.table("audit_log")))

    def test_client_role_cannot_analyze_or_read_internal_results(self):
        before = {table: self.table(table) for table in TABLES}
        with patch("return_dispatcher.analysis.complete") as call:
            response = self.client.post("/api/cases/RC-6003/analyze", headers={"X-Role": "client"})
            self.assertEqual(response.status_code, 403)
            for url in ("/api/cases/RC-6003", "/api/cases/RC-6003/analyses", "/api/cases/RC-6003/prompt-preview"):
                self.assertEqual(self.client.get(url, headers={"X-Role": "client"}).status_code, 403)
        call.assert_not_called()
        self.assertEqual({table: self.table(table) for table in TABLES}, before)

    def test_unknown_case_closed_state_and_caller_context_do_not_reach_model(self):
        with patch("return_dispatcher.analysis.complete") as call:
            self.assertEqual(self.client.post("/api/cases/MISSING/analyze").status_code, 404)
            self.assertEqual(self.client.post("/api/cases/RC-6003/analyze", json={"route": "RECOMMEND_APPROVE"}).status_code, 400)
            self.db.execute("UPDATE cases SET status='RETURN_DENIED' WHERE case_id='RC-6003'")
            self.db.commit()
            self.assertEqual(self.client.post("/api/cases/RC-6003/analyze").status_code, 409)
        call.assert_not_called()

    def test_missing_instruction_or_credentials_prevents_network_call(self):
        with patch("return_dispatcher.analysis.complete") as call:
            self.app.config["AGENT_SPEC_PATH"] = self.root / "missing.md"
            self.assertEqual(self.client.post("/api/cases/RC-6003/analyze").status_code, 503)
            self.app.config["AGENT_SPEC_PATH"] = create_app(self.config).config["AGENT_SPEC_PATH"]
            self.app.config["YANDEX_API_KEY"] = ""
            self.assertEqual(self.client.post("/api/cases/RC-6003/analyze").status_code, 503)
        call.assert_not_called()
        self.assertEqual(self.table("agent_results"), [])

    def test_context_change_during_call_prevents_stale_save(self):
        answer = result_for(build_context("RC-6003"))
        def change_context(*args):
            self.db.execute("UPDATE cases SET letter='Changed' WHERE case_id='RC-6003'")
            self.db.commit()
            return json.dumps(answer)
        with patch("return_dispatcher.analysis.complete", side_effect=change_context):
            response = self.client.post("/api/cases/RC-6003/analyze")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"]["code"], "CONTEXT_CHANGED")
        self.assertEqual(self.table("agent_results"), [])

    def test_output_secrets_plain_or_escaped_are_not_saved(self):
        answer = result_for(build_context("RC-6003"))
        answer["rationale"] = self.config["YANDEX_API_KEY"]
        text = json.dumps(answer)
        for payload in (text, text.replace("fake-test-secret", "\\u0066ake-test-secret")):
            with patch("return_dispatcher.analysis.complete", return_value=payload):
                response = self.client.post("/api/cases/RC-6003/analyze")
            self.assertEqual(response.get_json()["error"]["code"], "UNSAFE_MODEL_OUTPUT")
            self.assertNotIn(self.config["YANDEX_API_KEY"], response.get_data(as_text=True))
        self.assertEqual(self.table("agent_results"), [])
        self.assertNotIn(self.config["YANDEX_API_KEY"], json.dumps(self.table("audit_log")))

    def test_database_failure_does_not_leave_partially_saved_analysis(self):
        self.db.executescript("""CREATE TRIGGER fail_success_audit BEFORE INSERT ON audit_log
            WHEN NEW.event_type = 'ANALYSIS_SUCCEEDED'
            BEGIN SELECT RAISE(ABORT, 'test failure'); END;""")
        answer = result_for(build_context("RC-6003"))
        before = self.protected_snapshot()
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps(answer)):
            response = self.client.post("/api/cases/RC-6003/analyze")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.table("agent_results"), [])
        self.assertEqual(self.protected_snapshot(), before)

    def test_secret_in_source_prevents_request_and_audit_disclosure(self):
        self.db.execute("UPDATE cases SET letter=? WHERE case_id='RC-6003'", (self.config["YANDEX_API_KEY"],))
        self.db.commit()
        with patch("return_dispatcher.analysis.complete") as call:
            response = self.client.post("/api/cases/RC-6003/analyze")
        call.assert_not_called()
        self.assertEqual(response.get_json()["error"]["code"], "UNSAFE_CONTEXT")
        self.assertNotIn(self.config["YANDEX_API_KEY"], json.dumps(self.table("audit_log")))

    def assert_rejected(self, context, answer, code):
        with self.assertRaises(AnalysisError) as raised:
            parse_result(json.dumps(answer), context)
        self.assertEqual(raised.exception.code, code)

    def test_case_fact_rule_and_history_references(self):
        context = build_context("RC-6003")
        for mutate, code in (
            (lambda r: r.update(case_id="OTHER"), "CASE_ID_MISMATCH"),
            (lambda r: r["facts"][0].update(sources=["/order/items/999/sku"]), "FACT_SOURCE_INVALID"),
            (lambda r: r["facts"][0].update(sources=["/order/items/-1/sku"]), "FACT_SOURCE_INVALID"),
            (lambda r: r["applied_rules"][0].update(rule_id="C-4"), "RULE_CATEGORY_MISMATCH"),
            (lambda r: r.update(related_history=[{"record_id": "OTHER", "explanation": "Test"}]), "HISTORY_REFERENCE_INVALID"),
        ):
            with self.subTest(code=code):
                answer = result_for(context)
                mutate(answer)
                self.assert_rejected(context, answer, code)

    def test_expiry_and_c3_c5_information_priority(self):
        for case_id in ("RC-6001", "RC-6002", "RC-6006", "RC-6003", "RC-6010"):
            context = build_context(case_id)
            context["computed_facts"].update(days_since_delivery=15, within_return_window=False)
            self.assert_rejected(context, result_for(context, "RECOMMEND_APPROVE"), "RETURN_WINDOW_VIOLATION")
            parse_result(json.dumps(result_for(context, "RECOMMEND_DENY")), context)
            if context["order"]["items"][0]["category"] in {"HOME_GOODS", "KITCHEN_APPLIANCES"}:
                parse_result(json.dumps(result_for(context)), context)
                self.assert_rejected(context, result_for(context, "MANUAL_REVIEW"), "RETURN_WINDOW_PRIORITY")
            else:
                self.assert_rejected(context, result_for(context), "RETURN_WINDOW_PRIORITY")

    def test_c4_price_boundaries_and_expired_manual_priority(self):
        for price in (29999, 30000, 30001):
            context = build_context("RC-6004")
            context["order"]["items"][0]["price_rub"] = price
            answer = result_for(context, "RECOMMEND_APPROVE", "C-4")
            if price >= 30000:
                self.assert_rejected(context, answer, "MANUAL_REVIEW_REQUIRED")
                context["computed_facts"].update(days_since_delivery=15, within_return_window=False)
                parse_result(json.dumps(result_for(context, "MANUAL_REVIEW", "C-4")), context)
            else:
                parse_result(json.dumps(answer), context)
        context = build_context("RC-6001")
        context["order"]["items"][0]["price_rub"] = 64500
        parse_result(json.dumps(result_for(context, "RECOMMEND_APPROVE", "C-1")), context)

    def test_unknown_delivery_cannot_support_approval(self):
        context = build_context("RC-6003")
        context["order"]["delivered_at"] = None
        context["computed_facts"].update(days_since_delivery=None, within_return_window=None)
        self.assert_rejected(context, result_for(context, "RECOMMEND_APPROVE"), "RETURN_WINDOW_UNKNOWN")
        parse_result(json.dumps(result_for(context)), context)

    def test_rule_must_exist_in_actual_policy_file(self):
        policy_directory = self.root / "policy"
        policy_directory.mkdir()
        (policy_directory / "return-policy.md").write_text("## P-1. Test\n", encoding="utf-8")
        (policy_directory / "category-rules.md").write_text("## C-3. Test\n", encoding="utf-8")
        self.app.config["POLICY_DIRECTORY"] = policy_directory
        context = build_context("RC-6003")
        self.assert_rejected(context, result_for(context, rule="P-2"), "RULE_REFERENCE_INVALID")

    def test_duplicate_requires_qualifying_same_order_history(self):
        context = build_context("RC-6005")
        answer = result_for(context, "DUPLICATE_OR_PROCESSED", "P-4")
        answer["related_history"] = [{"record_id": "RH-5887", "explanation": "Тестовое сопоставление."}]
        parse_result(json.dumps(answer), context)
        information = build_context("RC-6014")
        answer = result_for(information, "DUPLICATE_OR_PROCESSED", "P-4")
        answer["related_history"] = [{"record_id": "RH-5896", "explanation": "Test"}]
        self.assert_rejected(information, answer, "DUPLICATE_NOT_SUPPORTED")
        context["return_history"][0]["line_id"] = "2"
        answer = result_for(context, "DUPLICATE_OR_PROCESSED", "P-4")
        answer["facts"][0]["sources"] = ["/order/items/0/sku"]
        answer["related_history"] = [{"record_id": "RH-5887", "explanation": "Test"}]
        self.assert_rejected(context, answer, "DUPLICATE_ITEM_MISMATCH")


if __name__ == "__main__":
    unittest.main()
