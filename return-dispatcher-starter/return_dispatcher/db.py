"""SQLite connections, transactional seed import, and management commands."""

import json
import sqlite3
from pathlib import Path

import click
from flask import current_app, g


TABLES = (
    "orders", "order_items", "cases", "return_history",
    "agent_results", "manager_decisions", "audit_log", "return_history_items",
)


def get_db():
    if "db" not in g:
        path = Path(current_app.config["DATABASE"])
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        g.db = connection
    return g.db


def close_db(exception=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _insert(connection, table, key_columns, values):
    # Identifiers are internal constants; all source values are bound parameters.
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    keys = ", ".join(key_columns)
    connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT ({keys}) DO NOTHING",
        tuple(values.values()),
    )


def _migrate_imported_tables(connection):
    """Remove legacy redundant columns while preserving rows and relationships."""
    for table, removed_columns in (
        ("orders", ("company", "source_json")),
        ("cases", ("company", "source_json")),
        ("order_items", ("source_json",)),
    ):
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        for column in removed_columns:
            if column in columns:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def _migrate_manager_decisions(connection):
    """Use summary for the decision text and remove the unrequested name field."""
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(manager_decisions)")}
    if "rationale" in columns and "summary" not in columns:
        connection.execute("ALTER TABLE manager_decisions RENAME COLUMN rationale TO summary")
    if "manager_name" in columns:
        connection.execute("ALTER TABLE manager_decisions DROP COLUMN manager_name")


def initialize_database(*, reset=False):
    """Create/import, or reset/import atomically; never rewrite seed files.

    Existing rows are left intact on reimport, including application statuses,
    analyses and decisions. Only reset removes runtime data.
    """
    source = Path(current_app.config["SEED_DIRECTORY"])
    documents = {}
    for name in ("orders", "open-cases", "return-history"):
        documents[name] = json.loads((source / f"{name}.json").read_text(encoding="utf-8"))

    connection = get_db()
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    try:
        connection.executescript("BEGIN IMMEDIATE;\n" + schema)
        _migrate_imported_tables(connection)
        _migrate_manager_decisions(connection)
        if reset:
            for table in (
                "audit_log", "return_history_items", "return_history", "manager_decisions", "agent_results",
                "cases", "order_items", "orders",
            ):
                connection.execute(f"DELETE FROM {table}")

        for order in documents["orders"]["orders"]:
            values = {key: value for key, value in order.items() if key != "items"}
            _insert(connection, "orders", ("order_number",), values)
            for item in order["items"]:
                _insert(connection, "order_items", ("order_number", "line_id"), {
                    **item, "order_number": order["order_number"],
                })

        for case in documents["open-cases"]["cases"]:
            _insert(connection, "cases", ("case_id",), case)

        for record in documents["return-history"]["history"]:
            # No source case_id or line_id: leave them NULL, never guess from text.
            _insert(connection, "return_history", ("record_id",), {
                **record, "source_json": _json(record),
            })
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def database_counts():
    connection = get_db()
    return {
        table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in TABLES
    }


def _run_import(*, reset=False):
    try:
        initialize_database(reset=reset)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        # Do not print source payloads or configuration values in error messages.
        raise click.ClickException(
            f"Database import failed ({type(error).__name__}); transaction rolled back."
        ) from error
    click.echo(json.dumps(database_counts(), ensure_ascii=False))


def init_app(app):
    app.teardown_appcontext(close_db)

    @app.cli.command("init-db")
    def init_db_command():
        """Create the schema and import initial data without overwriting rows."""
        _run_import()

    @app.cli.command("import-data")
    def import_data_command():
        """Reimport missing seed rows, preserving existing application data."""
        _run_import()

    @app.cli.command("reset-db")
    @click.option("--yes", is_flag=True, help="Confirm deletion of local processing data.")
    def reset_db_command(yes):
        """Delete runtime data and restore the original seed set atomically."""
        if not yes:
            click.confirm("Delete all local processing data and restore seed data?", abort=True)
        _run_import(reset=True)

    @app.cli.command("db-info")
    def db_info_command():
        """Show row counts for the initialized database."""
        click.echo(json.dumps(database_counts(), ensure_ascii=False))
