from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from return_dispatcher import create_app
from return_dispatcher.analysis import run_analysis
from return_dispatcher.context import build_context
from return_dispatcher.db import TABLES, get_db, initialize_database
from return_dispatcher.decisions import _request


class DecisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {"TESTING": True, "DATABASE": self.root / "test.sqlite3",
                       "YANDEX_API_KEY": "test-secret-for-decisions", "YANDEX_FOLDER_ID": "test-folder",
                       "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt-5.1/latest"}
        self.app = create_app(self.config)
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        initialize_database()
        self.db = get_db()
        self.client = self.app.test_client()

    def rows(self, table):
        return [dict(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def snapshot(self):
        return {name: self.rows(name) for name in TABLES}

    def seed(self, case_id="RC-6001", route=None):
        context = build_context(case_id)
        category = context["order"]["items"][0]["category"]
        if route is None:
            if category == "HIGH_VALUE_ELECTRONICS":
                route = "MANUAL_REVIEW"
            elif context["computed_facts"]["within_return_window"] is False and category in {
                    "APPAREL", "PERSONAL_ELECTRONICS", "WEARABLE_ELECTRONICS"}:
                route = "RECOMMEND_DENY"
            else:
                route = "NEED_MORE_INFORMATION"
        answer = {
            "case_id": case_id, "route": route, "rationale": "Тестовая рекомендация.",
            "facts": [{"text": "Тестовый факт.", "sources": ["/case/letter"]}],
            "applied_rules": [{"rule_id": "P-2", "explanation": "Тестовое правило."}],
            "missing_information": ["Тестовое сведение"] if route == "NEED_MORE_INFORMATION" else [],
            "questions": ["Тестовый вопрос?"] if route == "NEED_MORE_INFORMATION" else [],
            "uncertainties": [], "related_history": [],
            "escalation_reason": "Тестовая передача." if route == "MANUAL_REVIEW" else None,
            "customer_draft_md": "# Клиент\nЧерновик.", "manager_draft_md": "# Менеджер\nЗаметка.",
        }
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps(answer)):
            return run_analysis(case_id)

    def payload(self, analysis, decision="RETURN_AUTHORIZED", **changes):
        return {"agent_result_id": analysis["id"], "decision": decision,
                "summary": "Менеджер проверил сведения и обосновал решение.", "reason_code": "ITEM_NOT_SUITABLE",
                "item_line_ids": ["1"], "facts_confirmed": decision == "RETURN_AUTHORIZED", **changes}

    def post(self, case_id, payload):
        return self.client.post(f"/api/cases/{case_id}/decision", json=payload)

    def clone_case(self, source="RC-6001", target="TEST-SECOND"):
        self.db.execute("""INSERT INTO cases
            (case_id,order_number,status,opened_at,channel,sender_name,subject,letter)
            SELECT ?,order_number,'OPEN',opened_at,channel,sender_name,subject,letter FROM cases WHERE case_id=?""",
            (target, source))
        self.db.commit()
        return target

    def assert_error(self, response, code):
        self.assertGreaterEqual(response.status_code, 400, response.get_json())
        self.assertEqual(response.get_json()["error"]["code"], code)

    def test_all_five_decisions_have_correct_status_history_and_authorization(self):
        sources = self.rows("orders"), self.rows("order_items")
        for case_id, decision, reason in (
            ("RC-6001", "RETURN_AUTHORIZED", "SIZE_NOT_SUITABLE"),
            ("RC-6002", "RETURN_DENIED", "DEVICE_USED"),
            ("RC-6003", "AWAITING_INFORMATION", "REASON_NOT_SPECIFIED"),
            ("RC-6004", "MANUAL_REVIEW", "ITEM_DAMAGED"),
            ("RC-6005", "CLOSED_AS_DUPLICATE", "ITEM_DOES_NOT_WORK"),
        ):
            with self.subTest(decision=decision):
                analysis = self.seed(case_id)
                before_analysis = self.rows("agent_results")
                response = self.post(case_id, self.payload(analysis, decision, reason_code=reason))
                self.assertEqual(response.status_code, 200, response.get_json())
                result = response.get_json()
                self.assertFalse(result["replayed"])
                self.assertEqual(result["status"], decision)
                manager = result["manager_decision"]
                self.assertEqual(manager["agent_result_id"], analysis["id"])
                self.assertEqual(manager["item_line_ids"], ["1"])
                self.assertEqual(bool(manager["authorization_reference"]), decision == "RETURN_AUTHORIZED")
                card = self.client.get(f"/api/cases/{case_id}").get_json()
                self.assertEqual(card["case"]["status"], decision)
                self.assertEqual(card["manager_decision"], manager)
                history = self.db.execute("SELECT * FROM return_history WHERE case_id=?", (case_id,)).fetchone()
                self.assertEqual(history["status"], decision)
                self.assertEqual(history["authorization_reference"], manager["authorization_reference"])
                self.assertEqual(history["closed_at"] is None, decision in {"AWAITING_INFORMATION", "MANUAL_REVIEW"})
                audit = self.rows("audit_log")[-1]
                self.assertEqual(audit["event_type"], "MANAGER_DECISION_SAVED")
                self.assertEqual((audit["previous_status"], audit["new_status"]), ("OPEN", decision))
                self.assertEqual(audit["manager_decision_id"], manager["id"])
                self.assertEqual(self.rows("agent_results"), before_analysis)
        self.assertEqual(len(self.rows("manager_decisions")), 5)
        self.assertEqual(len([r for r in self.rows("return_history") if r["case_id"] and r["authorization_reference"]]), 1)
        self.assertEqual((self.rows("orders"), self.rows("order_items")), sources)

    def test_manager_can_change_recommendation_with_explicit_confirmation(self):
        analysis = self.seed("RC-6003")
        response = self.post("RC-6003", self.payload(analysis))
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(analysis["route"], "NEED_MORE_INFORMATION")
        self.assertEqual(response.get_json()["status"], "RETURN_AUTHORIZED")
        self.assertTrue(json.loads(self.rows("audit_log")[-1]["details_json"])["recommendation_changed"])

    def test_human_review_can_authorize_c4_without_automatic_model_approval(self):
        analysis = self.seed("RC-6004")
        self.assertEqual(analysis["route"], "MANUAL_REVIEW")
        response = self.post("RC-6004", self.payload(analysis, summary="Менеджер завершил ручную проверку товара."))
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(response.get_json()["manager_decision"]["authorization_reference"])

    def test_identical_retries_and_reopen_are_idempotent(self):
        analysis = self.seed()
        payload = self.payload(analysis)
        first = self.post("RC-6001", payload).get_json()
        snapshot = self.snapshot()
        second = self.post("RC-6001", payload).get_json()
        self.assertTrue(second["replayed"])
        self.assertEqual(first["manager_decision"], second["manager_decision"])
        self.assertEqual(self.snapshot(), snapshot)
        client = create_app(self.config).test_client()
        self.assertEqual(client.get("/api/cases/RC-6001").get_json()["manager_decision"], first["manager_decision"])

    def test_concurrent_retries_create_one_authorization(self):
        payload = self.payload(self.seed())
        def post():
            with self.app.test_client() as client:
                response = client.post("/api/cases/RC-6001/decision", json=payload)
                return response.status_code, response.get_json()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: post(), range(2)))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(len({body["manager_decision"]["authorization_reference"] for _, body in results}), 1)
        self.assertEqual(len(self.rows("manager_decisions")), 1)
        self.assertEqual(len([r for r in self.rows("audit_log") if r["event_type"] == "MANAGER_DECISION_SAVED"]), 1)

    def test_saved_decision_and_non_open_transitions_cannot_be_overwritten(self):
        analysis = self.seed()
        self.assertEqual(self.post("RC-6001", self.payload(analysis)).status_code, 200)
        before = self.rows("manager_decisions"), self.rows("return_history"), self.rows("cases")
        self.assert_error(self.post("RC-6001", self.payload(analysis, "RETURN_DENIED")), "DECISION_ALREADY_SAVED")
        self.assertEqual((self.rows("manager_decisions"), self.rows("return_history"), self.rows("cases")), before)
        self.db.execute("UPDATE cases SET status='MANUAL_REVIEW' WHERE case_id='RC-6002'")
        self.db.commit()
        self.assert_error(self.post("RC-6002", self.payload(analysis)), "DECISION_TRANSITION_INVALID")

    def test_latest_analysis_and_unchanged_context_are_required(self):
        first = self.seed()
        second = self.seed()
        self.assert_error(self.post("RC-6001", self.payload(first)), "ANALYSIS_STALE")
        self.db.execute("UPDATE cases SET letter='Changed' WHERE case_id='RC-6001'")
        self.db.commit()
        self.assert_error(self.post("RC-6001", self.payload(second)), "ANALYSIS_CONTEXT_CHANGED")
        self.assertEqual(self.rows("manager_decisions"), [])

    def test_no_analysis_unknown_case_and_client_role(self):
        payload = self.payload({"id": 123})
        self.assert_error(self.post("RC-6001", payload), "ANALYSIS_REQUIRED")
        self.assertEqual(self.post("MISSING", payload).status_code, 404)
        snapshot = self.snapshot()
        response = self.client.post("/api/cases/RC-6001/decision", json=payload, headers={"X-Role": "client"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.snapshot(), snapshot)

    def test_bad_payloads_invalid_items_and_missing_confirmation(self):
        analysis = self.seed()
        payload = self.payload(analysis)
        for changes in ({"decision": "OPEN"}, {"decision": "RECOMMEND_APPROVE"}, {"agent_result_id": True},
                        {"manager_name": " "}, {"rationale": "deprecated"}, {"summary": ""}, {"reason_code": ""},
                        {"item_line_ids": ["1", "1"]}, {"facts_confirmed": "true"}):
            with self.subTest(changes=changes):
                self.assert_error(self.post("RC-6001", {**payload, **changes}), "DECISION_REQUEST_INVALID")
        self.assert_error(self.post("RC-6001", {**payload, "authorization_reference": "RA-FAKE"}), "DECISION_REQUEST_INVALID")
        self.assert_error(self.post("RC-6001", {**payload, "item_line_ids": ["2"]}), "DECISION_ITEM_INVALID")
        self.assert_error(self.post("RC-6001", {**payload, "item_line_ids": []}), "DECISION_ITEM_REQUIRED")
        self.assert_error(self.post("RC-6001", {**payload, "facts_confirmed": False}), "FACTS_CONFIRMATION_REQUIRED")
        self.assertEqual(self.rows("manager_decisions"), [])

    def test_expired_or_unknown_delivery_cannot_be_approved(self):
        analysis = self.seed("RC-6013")
        self.assert_error(self.post("RC-6013", self.payload(analysis)), "RETURN_WINDOW_VIOLATION")
        self.db.execute("UPDATE orders SET delivered_at=NULL WHERE order_number='SC-84721'")
        self.db.commit()
        analysis = self.seed()
        self.assert_error(self.post("RC-6001", self.payload(analysis)), "RETURN_WINDOW_VIOLATION")

    def test_existing_authorization_or_closed_denial_blocks_same_basis(self):
        self.db.execute("UPDATE orders SET delivered_at='2026-08-28' WHERE order_number='SC-84502'")
        self.db.commit()
        for status in ("RETURN_AUTHORIZED", "RETURN_DENIED"):
            with self.subTest(status=status):
                if status == "RETURN_DENIED":
                    self.db.execute("UPDATE return_history SET status='RETURN_DENIED',authorization_reference=NULL WHERE record_id='RH-5887'")
                    self.db.commit()
                analysis = self.seed("RC-6005")
                self.assert_error(self.post("RC-6005", self.payload(analysis, reason_code=" item_does_not_work ")), "DUPLICATE_AUTHORIZATION")
        self.assertEqual(self.rows("manager_decisions"), [])

    def test_information_contact_for_another_basis_does_not_block_approval(self):
        analysis = self.seed("RC-6014")
        response = self.post("RC-6014", self.payload(analysis, reason_code="BOWL_SCUFFED"))
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_one_authorization_links_multiple_items_and_reset_clears_links(self):
        analysis = self.seed("RC-6016")
        response = self.post("RC-6016", self.payload(analysis, item_line_ids=["1", "2"]))
        self.assertEqual(response.status_code, 200, response.get_json())
        decision = response.get_json()["manager_decision"]
        history = self.db.execute("SELECT * FROM return_history WHERE record_id=?", (decision["history_record_id"],)).fetchone()
        self.assertIsNone(history["line_id"])
        self.assertEqual(decision["item_line_ids"], ["1", "2"])
        self.assertEqual(len(self.rows("return_history_items")), 2)
        card = self.client.get("/api/cases/RC-6016").get_json()
        self.assertEqual(card["return_history"][0]["item_line_ids"], ["1", "2"])
        self.assertEqual(len([r for r in self.rows("return_history") if r["case_id"] == "RC-6016"]), 1)
        initialize_database()
        self.assertEqual(len(self.rows("return_history_items")), 2)
        initialize_database(reset=True)
        self.assertEqual(self.rows("return_history_items"), [])
        self.assertEqual(len(self.rows("return_history")), 4)

    def test_other_case_cannot_duplicate_authorization_but_other_item_can(self):
        second = self.clone_case("RC-6016")
        first = self.seed("RC-6016")
        self.assertEqual(self.post("RC-6016", self.payload(first)).status_code, 200)
        analysis = self.seed(second)
        self.assert_error(self.post(second, self.payload(analysis)), "DUPLICATE_AUTHORIZATION")
        response = self.post(second, self.payload(analysis, item_line_ids=["2"]))
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_duplicate_closure_must_cover_all_selected_items(self):
        second = self.clone_case("RC-6016")
        self.assertEqual(self.post("RC-6016", self.payload(self.seed("RC-6016")) ).status_code, 200)
        analysis = self.seed(second)
        self.assert_error(self.post(second, self.payload(analysis, "CLOSED_AS_DUPLICATE", item_line_ids=["1", "2"])), "DUPLICATE_NOT_CONFIRMED")
        self.assertEqual(self.post(second, self.payload(analysis, "CLOSED_AS_DUPLICATE")).status_code, 200)

    def test_unknown_history_item_is_not_guessed(self):
        self.db.execute("""INSERT INTO return_history
            (record_id,order_number,opened_at,closed_at,status,reason_code,summary)
            VALUES ('TEST-HISTORY','SC-84922','2026-09-01','2026-09-02','RETURN_DENIED','SAME','Unknown item')""")
        self.db.commit()
        analysis = self.seed("RC-6016")
        self.assert_error(self.post("RC-6016", self.payload(analysis, reason_code="SAME")), "HISTORY_ITEM_AMBIGUOUS")
        self.assert_error(self.post("RC-6016", self.payload(analysis, "CLOSED_AS_DUPLICATE", reason_code="SAME")), "DUPLICATE_NOT_CONFIRMED")
        response = self.post("RC-6016", self.payload(analysis, "MANUAL_REVIEW", reason_code="SAME", item_line_ids=[]))
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_transaction_failure_rolls_back_decision_history_and_status(self):
        analysis = self.seed()
        snapshot = self.snapshot()
        self.db.executescript("""CREATE TRIGGER fail_decision BEFORE INSERT ON audit_log
            WHEN NEW.event_type='MANAGER_DECISION_SAVED' BEGIN SELECT RAISE(ABORT,'test'); END;""")
        response = self.post("RC-6001", self.payload(analysis))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.snapshot(), snapshot)

    def test_history_item_link_cannot_point_to_another_order(self):
        response = self.post("RC-6001", self.payload(self.seed()))
        self.assertEqual(response.status_code, 200)
        record_id = response.get_json()["manager_decision"]["history_record_id"]
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db:
                self.db.execute("INSERT INTO return_history_items (record_id,order_number,line_id) VALUES (?,?,?)",
                                (record_id, "SC-84922", "2"))
        self.assertEqual(len(self.rows("return_history_items")), 1)

    def test_secret_is_not_saved_or_echoed(self):
        analysis = self.seed()
        secret = self.config["YANDEX_API_KEY"]
        response = self.post("RC-6001", self.payload(analysis, summary=secret))
        self.assert_error(response, "UNSAFE_DECISION")
        self.assertNotIn(secret, response.get_data(as_text=True))
        self.assertNotIn(secret, json.dumps(self.rows("audit_log")))
        self.assertEqual(self.rows("manager_decisions"), [])

    def test_summary_is_saved_verbatim_without_name_or_added_item_text(self):
        analysis = self.seed("RC-6016")
        summary = "  Проверка завершена.\nВозврат согласован по двум позициям.  "
        response = self.post("RC-6016", self.payload(analysis, summary=summary, item_line_ids=["1", "2"]))
        self.assertEqual(response.status_code, 200, response.get_json())
        decision = response.get_json()["manager_decision"]
        self.assertEqual(decision["summary"], summary)
        self.assertNotIn("manager_name", decision)
        self.assertNotIn("rationale", decision)
        history = self.db.execute("SELECT summary FROM return_history WHERE record_id=?", (decision["history_record_id"],)).fetchone()
        self.assertEqual(history["summary"], summary)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(manager_decisions)")}
        self.assertNotIn("manager_name", columns)
        self.assertNotIn("rationale", columns)

    def test_reason_code_is_manual_ascii_code_without_dictionary(self):
        payload = self.payload({"id": 123})
        for code in ("CUSTOM_CODE_42", "mixedCase_2", "X"):
            with self.subTest(code=code):
                self.assertEqual(_request({**payload, "reason_code": code})["reason_code"], code)
        analysis = self.seed()
        for code in ("ПРИЧИНА", "BAD CODE", "BAD-CODE", "42_REASON", "REASON\nCODE"):
            with self.subTest(code=code):
                response = self.post("RC-6001", self.payload(analysis, reason_code=code))
                self.assert_error(response, "REASON_CODE_INVALID")
        self.assertEqual(self.rows("manager_decisions"), [])


if __name__ == "__main__":
    unittest.main()
