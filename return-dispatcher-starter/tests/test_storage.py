import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from return_dispatcher import PROJECT_ROOT, create_app
from return_dispatcher.db import database_counts, get_db, initialize_database


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "data"
        shutil.copytree(PROJECT_ROOT / "data", self.source, ignore=shutil.ignore_patterns("runtime"))
        self.app = create_app({
            "TESTING": True,
            "DATABASE": self.root / "runtime" / "test.sqlite3",
            "SEED_DIRECTORY": self.source,
        })
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.source_bytes = {path.name: path.read_bytes() for path in self.source.glob("*.json")}
        initialize_database()
        self.db = get_db()

    def document(self, name):
        return json.loads(self.source_bytes[name + ".json"])

    def add_analysis(self, case_id="RC-6001"):
        return self.db.execute(
            """INSERT INTO agent_results (
                case_id, route, rationale, facts_json, applied_rules_json,
                missing_information_json, questions_json, uncertainties_json,
                related_history_json, customer_draft_md, manager_draft_md
            ) VALUES (?, 'MANUAL_REVIEW', 'Storage test', '[]', '[]', '[]',
                      '[]', '[]', '[]', '# Клиент\nЧерновик', '# Менеджер\nЗаметка')""",
            (case_id,),
        ).lastrowid

    def add_processing_data(self):
        first = self.add_analysis()
        second = self.add_analysis()
        decision = self.db.execute(
            """INSERT INTO manager_decisions
               (case_id, agent_result_id, decision, summary)
               VALUES ('RC-6001', ?, 'TEST_DECISION', 'Storage test')""",
            (second,),
        ).lastrowid
        self.db.execute(
            """INSERT INTO return_history
               (record_id, order_number, case_id, line_id, manager_decision_id,
                opened_at, closed_at, status, reason_code, summary)
               VALUES ('RH-TEST', 'SC-84721', 'RC-6001', '1', ?,
                       '2026-09-10', '2026-09-11', 'TEST_COMPLETED', 'TEST', 'Test')""",
            (decision,),
        )
        self.db.execute(
            """INSERT INTO audit_log
               (case_id, agent_result_id, manager_decision_id, event_type,
                used_data_json, details_json, previous_status, new_status)
               VALUES ('RC-6001', ?, ?, 'storage_test', '{"order":"SC-84721"}',
                       '{"route":"MANUAL_REVIEW"}', 'OPEN', 'TEST_COMPLETED')""",
            (second, decision),
        )
        self.db.execute("UPDATE cases SET status = 'TEST_COMPLETED' WHERE case_id = 'RC-6001'")
        self.db.commit()
        return first, second

    def test_import_matches_all_source_fields_and_relationships(self):
        self.assertEqual(database_counts(), {
            "orders": 16, "order_items": 17, "cases": 16, "return_history": 4,
            "agent_results": 0, "manager_decisions": 0, "audit_log": 0, "return_history_items": 0,
        })
        for table in ("cases", "orders", "order_items"):
            columns = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            self.assertNotIn("company", columns)
            self.assertNotIn("source_json", columns)
        for order in self.document("orders")["orders"]:
            row = self.db.execute("SELECT * FROM orders WHERE order_number = ?", (order["order_number"],)).fetchone()
            for field, value in order.items():
                if field != "items":
                    self.assertEqual(row[field], value)
            items = self.db.execute(
                "SELECT * FROM order_items WHERE order_number = ? ORDER BY line_id",
                (order["order_number"],),
            ).fetchall()
            self.assertEqual(len(items), len(order["items"]))
            for row, expected in zip(items, order["items"]):
                for field, value in expected.items():
                    self.assertEqual(row[field], value)
        for table, document, key in (
            ("cases", "open-cases", "cases"),
            ("return_history", "return-history", "history"),
        ):
            records = self.document(document)[key]
            id_field = "case_id" if table == "cases" else "record_id"
            for record in records:
                row = self.db.execute(f"SELECT * FROM {table} WHERE {id_field} = ?", (record[id_field],)).fetchone()
                for field, value in record.items():
                    self.assertEqual(row[field], value)
                if table == "return_history":
                    self.assertEqual(json.loads(row["source_json"]), record)
                    self.assertIsNone(row["case_id"])
                    self.assertIsNone(row["line_id"])
        joined = self.db.execute(
            """SELECT count(*) FROM return_history h
               JOIN orders o USING (order_number) JOIN cases c USING (order_number)"""
        ).fetchone()[0]
        self.assertEqual(joined, 4)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual({p.name: p.read_bytes() for p in self.source.glob("*.json")}, self.source_bytes)

    def test_reimport_keeps_runtime_data_and_analysis_versions(self):
        first, second = self.add_processing_data()
        before = database_counts()
        initialize_database()
        initialize_database()
        self.assertEqual(database_counts(), before)
        self.assertEqual(self.db.execute("SELECT status FROM cases WHERE case_id='RC-6001'").fetchone()[0], "TEST_COMPLETED")
        rows = self.db.execute("SELECT id FROM agent_results WHERE case_id='RC-6001' ORDER BY id DESC").fetchall()
        self.assertEqual([row[0] for row in rows], [second, first])

    def add_legacy_columns(self):
        for table in ("orders", "cases"):
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN company TEXT NOT NULL DEFAULT 'Клевер Маркет'")
        for table in ("orders", "cases", "order_items"):
            self.db.execute(
                f"ALTER TABLE {table} ADD COLUMN source_json TEXT NOT NULL "
                "DEFAULT '{}' CHECK (json_valid(source_json))"
            )
        self.db.commit()

    def snapshot(self):
        return {
            table: [dict(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in database_counts()
        }

    def test_existing_database_migration_preserves_processing_data(self):
        self.add_processing_data()
        before = self.snapshot()
        self.add_legacy_columns()
        initialize_database()
        self.assertEqual(self.snapshot(), before)
        initialize_database()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_decision_migration_removes_name_and_preserves_summary_and_links(self):
        self.add_processing_data()
        before = self.snapshot()
        self.db.execute("ALTER TABLE manager_decisions RENAME COLUMN summary TO rationale")
        self.db.execute("ALTER TABLE manager_decisions ADD COLUMN manager_name TEXT NOT NULL DEFAULT 'Тест'")
        self.db.commit()
        initialize_database()
        self.assertEqual(self.snapshot(), before)
        initialize_database()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_import_rolls_back_decision_schema_migration(self):
        self.add_processing_data()
        self.db.execute("ALTER TABLE manager_decisions RENAME COLUMN summary TO rationale")
        self.db.execute("ALTER TABLE manager_decisions ADD COLUMN manager_name TEXT NOT NULL DEFAULT 'Тест'")
        self.db.commit()
        before = self.snapshot()
        source = self.document("open-cases")
        source["cases"][0]["order_number"] = "MISSING"
        (self.source / "open-cases.json").write_text(json.dumps(source), encoding="utf-8")
        with self.assertRaises(sqlite3.IntegrityError):
            initialize_database(reset=True)
        self.assertEqual(self.snapshot(), before)

    def test_migration_is_rolled_back_if_import_fails(self):
        self.add_processing_data()
        self.add_legacy_columns()
        before = self.snapshot()
        source = self.document("open-cases")
        source["cases"][0]["order_number"] = "MISSING-ORDER"
        (self.source / "open-cases.json").write_text(json.dumps(source), encoding="utf-8")
        with self.assertRaises(sqlite3.IntegrityError):
            initialize_database(reset=True)
        self.assertEqual(self.snapshot(), before)

    def test_processing_data_survives_reopening(self):
        self.add_processing_data()
        with self.app.app_context():
            other = get_db()
            self.assertIsNot(other, self.db)
            self.assertEqual(database_counts()["agent_results"], 2)
            row = other.execute("SELECT * FROM agent_results ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(row["customer_draft_md"], "# Клиент\nЧерновик")
            self.assertEqual(row["manager_draft_md"], "# Менеджер\nЗаметка")
            self.assertEqual(database_counts()["manager_decisions"], 1)
            self.assertEqual(database_counts()["audit_log"], 1)

    def test_reset_restores_seed_set_and_removes_processing_data(self):
        self.add_processing_data()
        initialize_database(reset=True)
        self.test_import_matches_all_source_fields_and_relationships()

    def test_failed_reset_rolls_back_deleted_rows(self):
        self.add_processing_data()
        before = database_counts()
        source = self.document("open-cases")
        source["cases"][0]["order_number"] = "MISSING-ORDER"
        (self.source / "open-cases.json").write_text(json.dumps(source), encoding="utf-8")
        with self.assertRaises(sqlite3.IntegrityError):
            initialize_database(reset=True)
        self.assertEqual(database_counts(), before)
        self.assertEqual(self.db.execute("SELECT status FROM cases WHERE case_id='RC-6001'").fetchone()[0], "TEST_COMPLETED")

    def test_invalid_json_does_not_touch_database(self):
        before = database_counts()
        (self.source / "orders.json").write_text("{", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            initialize_database(reset=True)
        self.assertEqual(database_counts(), before)

    def test_foreign_keys_reject_cross_case_and_cross_order_links(self):
        analysis = self.add_analysis()
        self.db.commit()
        for statement, parameters in (
            ("UPDATE cases SET order_number='MISSING' WHERE case_id='RC-6001'", ()),
            ("""INSERT INTO manager_decisions
                (case_id, agent_result_id, decision, summary)
                VALUES ('RC-6002', ?, 'TEST', 'test')""", (analysis,)),
            ("UPDATE return_history SET case_id='RC-6001' WHERE record_id='RH-5887'", ()),
            ("UPDATE return_history SET line_id='2' WHERE record_id='RH-5887'", ()),
            ("INSERT INTO audit_log (case_id, agent_result_id, event_type) VALUES ('RC-6002', ?, 'test')", (analysis,)),
            ("UPDATE return_history SET authorization_reference='RA-NEW' WHERE record_id='RH-5896'", ()),
            ("UPDATE agent_results SET facts_json='invalid' WHERE id=?", (analysis,)),
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.db.execute(statement, parameters)
                self.db.rollback()

    def test_ambiguous_history_is_not_assigned_to_an_item(self):
        data = self.document("orders")
        data["orders"][4]["items"].append({
            "line_id": "2", "sku": "EXTRA", "name": "Дополнительный товар",
            "category": "KITCHEN_APPLIANCES", "quantity": 1, "price_rub": 100,
        })
        (self.source / "orders.json").write_text(json.dumps(data), encoding="utf-8")
        initialize_database(reset=True)
        self.assertEqual(database_counts()["order_items"], 18)
        self.assertIsNone(self.db.execute("SELECT line_id FROM return_history WHERE record_id='RH-5887'").fetchone()[0])

    def test_cli_commands_and_reset_confirmation(self):
        runner = self.app.test_cli_runner()
        for command in ("init-db", "import-data", "db-info"):
            result = runner.invoke(args=[command])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(json.loads(result.output)["cases"], 16)
        self.add_processing_data()
        result = runner.invoke(args=["reset-db"], input="n\n")
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(database_counts()["agent_results"], 2)
        result = runner.invoke(args=["reset-db", "--yes"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output)["agent_results"], 0)


if __name__ == "__main__":
    unittest.main()
