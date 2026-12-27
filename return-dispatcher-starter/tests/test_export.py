import html
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from return_dispatcher import create_app
from return_dispatcher.analysis import get_all_analyses
from return_dispatcher.context import build_context
from return_dispatcher.db import TABLES, get_db, initialize_database
from return_dispatcher.reports import FIELDS, build_analysis_report
from test_analysis import result_for


class ExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = {
            "TESTING": True, "DATABASE": Path(directory.name) / "export.sqlite3",
            "YANDEX_API_KEY": "fake-test-secret", "YANDEX_FOLDER_ID": "test-folder",
            "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt-5.1/latest",
        }
        self.app = create_app(self.config)
        context = self.app.app_context()
        context.push()
        self.addCleanup(context.pop)
        initialize_database()
        self.client = self.app.test_client()

    def snapshot(self):
        return {table: [tuple(row) for row in get_db().execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in TABLES}

    def seed(self, case_id, **changes):
        answer = result_for(build_context(case_id))
        answer.update(changes)
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps(answer)):
            response = self.client.post(f"/api/cases/{case_id}/analyze")
        self.assertEqual(response.status_code, 200, response.get_json())

    @staticmethod
    def read_tables(report):
        """Decode table cells independently to compare every saved value."""
        tables = {}
        for section in report.split("## Обращение ")[1:]:
            case_id = section.splitlines()[0]
            rows = []
            for line in section.splitlines():
                if not line.startswith("| ") or line.startswith("| ID анализа"):
                    continue
                cells = line[2:-2].split(" | ")
                assert len(cells) == 4, "Model text must not introduce extra columns"
                rows.append([html.unescape(cell.replace("<br>", "\n")) for cell in cells])
            tables[case_id] = rows
        return tables

    def test_all_versions_fields_and_read_only_persistence(self):
        self.seed("RC-6003")
        self.seed("RC-6001")
        self.seed("RC-6003", uncertainties=["Неопределённость"])
        self.seed("RC-6005", related_history=[{"record_id": "RH-5887", "explanation": "Связанная запись"}])
        before = self.snapshot()
        results = get_all_analyses()
        report = build_analysis_report()
        tables = self.read_tables(report)
        self.assertEqual(set(tables), {"RC-6001", "RC-6003", "RC-6005"})
        self.assertEqual(report.count("| ID анализа |"), 3)
        self.assertEqual(len(tables["RC-6003"]), 2 * len(FIELDS))
        for case_id, rows in tables.items():
            expected = []
            for result in results:
                if result["case_id"] != case_id:
                    continue
                for field in FIELDS:
                    value = result[field]
                    if not isinstance(value, str):
                        value = json.dumps(value, ensure_ascii=False, indent=2)
                    expected.append([str(result["id"]), result["created_at"], field, value])
            self.assertEqual(rows, expected)
        self.assertEqual(build_analysis_report(), report)
        with create_app(self.config).app_context():
            self.assertEqual(build_analysis_report(), report)
        self.assertEqual(self.snapshot(), before)

    def test_empty_database(self):
        report = build_analysis_report()
        self.assertIn("Обращений: 0. Успешных анализов: 0.", report)
        self.assertEqual(self.read_tables(report), {})

    def test_failures_are_not_exported(self):
        self.seed("RC-6003")
        with patch("return_dispatcher.analysis.complete", return_value=json.dumps({
            "case_id": "RC-6003", "error": {"code": "ANALYSIS_FAILED", "message": "Служебная ошибка"},
        })):
            response = self.client.post("/api/cases/RC-6003/analyze")
        self.assertNotEqual(response.status_code, 200)
        self.assertGreater(get_db().execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 2)
        report = build_analysis_report()
        self.assertIn("Успешных анализов: 1.", report)
        self.assertNotIn("ANALYSIS_FAILED", report)
        self.assertNotIn("Служебная ошибка", report)

    def test_export_api_and_page_link_removed(self):
        self.assertFalse(any(rule.rule == "/api/analyses/export" for rule in self.app.url_map.iter_rules()))
        for method in ("GET", "POST"):
            self.assertEqual(self.client.open("/api/analyses/export", method=method).status_code, 404)
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("/api/analyses/export", page)
        self.assertNotIn("Скачать результаты", page)

    def test_drafts_round_trip_without_active_markup_or_broken_table(self):
        draft = '  # Заголовок\n```python\nprint(1)\n```\n| x | y |\n<br> & &#124;\\_\r\n<img src="https://example.test/pixel">\n  '
        self.seed("RC-6003", customer_draft_md=draft, rationale='<script>alert(1)</script>\n# Подмена')
        report = build_analysis_report()
        values = {row[2]: row[3] for row in self.read_tables(report)["RC-6003"]}
        self.assertEqual(values["customer_draft_md"], draft)
        self.assertEqual(values["rationale"], '<script>alert(1)</script>\n# Подмена')
        self.assertNotIn("<script>", report)
        self.assertNotIn("<img", report)

    def test_missing_database_schema_raises_error(self):
        get_db().execute("DROP TABLE agent_results")
        with self.assertRaises(sqlite3.DatabaseError):
            build_analysis_report()


if __name__ == "__main__":
    unittest.main()
