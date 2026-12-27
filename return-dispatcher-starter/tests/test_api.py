import json
from pathlib import Path
import tempfile
import unittest

from return_dispatcher import PROJECT_ROOT, create_app
from return_dispatcher.db import TABLES, get_db, initialize_database


class CaseReadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = {
            "TESTING": True,
            "DATABASE": Path(directory.name) / "test.sqlite3",
            "SEED_DIRECTORY": PROJECT_ROOT / "data",
        }
        self.app = create_app(self.config)
        with self.app.app_context():
            initialize_database()
        self.client = self.app.test_client()
        self.cases = self.read_source("open-cases")["cases"]
        self.orders = {order["order_number"]: order for order in self.read_source("orders")["orders"]}
        self.history = self.read_source("return-history")["history"]

    def read_source(self, name):
        return json.loads((PROJECT_ROOT / "data" / f"{name}.json").read_text(encoding="utf-8"))

    def snapshot(self):
        with self.app.app_context():
            connection = get_db()
            return {table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in TABLES}

    def test_queue_matches_seed_data(self):
        response = self.client.get("/api/cases")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/json")
        keys = ("case_id", "opened_at", "order_number", "subject", "status")
        expected = [{key: case[key] for key in keys} for case in self.cases]
        self.assertEqual(response.get_json(), {"cases": expected})

    def test_all_cards_match_cases_orders_items_and_order_history(self):
        before = self.snapshot()
        for case in self.cases:
            with self.subTest(case_id=case["case_id"]):
                response = self.client.get(f"/api/cases/{case['case_id']}")
                self.assertEqual(response.status_code, 200)
                data = response.get_json()
                self.assertEqual(data["case"], case)
                order = self.orders[case["order_number"]]
                expected_order = {**order, "items": [
                    {**item, "order_number": order["order_number"]} for item in order["items"]
                ]}
                self.assertEqual(data["order"], expected_order)
                expected_history = [
                    {**record, "case_id": None, "line_id": None, "manager_decision_id": None, "item_line_ids": []}
                    for record in self.history if record["order_number"] == case["order_number"]
                ]
                self.assertEqual(data["return_history"], expected_history)
        self.assertEqual(self.snapshot(), before, "Reading cards must not change any table")

    def test_two_item_order_and_information_only_history(self):
        data = self.client.get("/api/cases/RC-6016").get_json()
        self.assertEqual([item["line_id"] for item in data["order"]["items"]], ["1", "2"])
        self.assertEqual(data["return_history"], [])
        data = self.client.get("/api/cases/RC-6014").get_json()
        self.assertEqual(data["return_history"][0]["status"], "INFORMATION_PROVIDED")
        self.assertIsNone(data["return_history"][0]["authorization_reference"])
        self.assertIsNone(data["return_history"][0]["case_id"])

    def test_unknown_case_and_sql_input_return_json_404(self):
        before = self.snapshot()
        for case_id in ("DOES-NOT-EXIST", "RC-6001' OR '1'='1"):
            with self.subTest(case_id=case_id):
                response = self.client.get("/api/cases/" + case_id)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json()["error"]["code"], "CASE_NOT_FOUND")
        self.assertEqual(self.snapshot(), before)

    def test_queue_and_card_use_persisted_status_after_app_restart(self):
        with self.app.app_context():
            get_db().execute("UPDATE cases SET status='TEST_REVIEWED' WHERE case_id='RC-6001'")
            get_db().commit()
        before = self.snapshot()
        other_app = create_app(self.config)
        with other_app.test_client() as client:
            queue = client.get("/api/cases").get_json()["cases"]
            self.assertEqual(queue[0]["status"], "TEST_REVIEWED")
            card = client.get("/api/cases/RC-6001").get_json()
            self.assertEqual(card["case"]["status"], "TEST_REVIEWED")
        self.assertEqual(self.snapshot(), before)

    def test_empty_queue(self):
        other_app = create_app({**self.config, "DATABASE": self.config["DATABASE"].with_name("empty.sqlite3")})
        with other_app.app_context():
            schema = (PROJECT_ROOT / "return_dispatcher" / "schema.sql").read_text(encoding="utf-8")
            get_db().executescript(schema)
        self.assertEqual(other_app.test_client().get("/api/cases").get_json(), {"cases": []})

    def test_missing_schema_has_actionable_error_without_sql_details(self):
        other_app = create_app({**self.config, "DATABASE": self.config["DATABASE"].with_name("uninitialized.sqlite3")})
        for url in ("/api/cases", "/api/cases/RC-6001"):
            response = other_app.test_client().get(url)
            self.assertEqual(response.status_code, 503)
            error = response.get_json()["error"]
            self.assertEqual(error["code"], "DATABASE_UNAVAILABLE")
            self.assertIn("init-db", error["message"])
            self.assertNotIn("no such table", error["message"])

    def test_single_page_and_static_assets_are_served(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/html")
        html = response.get_data(as_text=True)
        self.assertIn('lang="ru"', html)
        self.assertIn('id="case-list"', html)
        self.assertIn('id="case-card"', html)
        for url in ("/static/app.js", "/static/style.css"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                response.close()

    def test_read_endpoints_reject_writes(self):
        before = self.snapshot()
        for method in ("post", "put", "patch", "delete"):
            for url in ("/api/cases", "/api/cases/RC-6001"):
                with self.subTest(method=method, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, 405)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
