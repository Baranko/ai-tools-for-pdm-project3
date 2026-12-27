"""Isolated browser fixture: temporary SQLite, synthetic analyses, no model calls."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import jsonify, request
from test_decisions import DecisionTests
from return_dispatcher.db import get_db, initialize_database


fixture = DecisionTests()
fixture.setUp()
app = fixture.app


def reset(mode="default"):
    with app.app_context():
        initialize_database(reset=True)
        connection = get_db()
        if mode == "expired":
            connection.execute("UPDATE orders SET delivered_at='2026-08-01' WHERE order_number='SC-84721'")
        if mode == "duplicate":
            connection.execute("UPDATE orders SET delivered_at='2026-08-28' WHERE order_number='SC-84502'")
        connection.commit()
        for number in range(6001, 6017):
            case_id = f"RC-{number}"
            if mode == "no_analysis" and number == 6001:
                continue
            route = "RECOMMEND_APPROVE" if number == 6001 and mode != "expired" else None
            fixture.seed(case_id, route)


@app.get("/_test/identity")
def identity():
    return jsonify(fixture="decision-ui-only", database="temporary")


@app.post("/_test/reset")
def reset_route():
    reset((request.get_json(silent=True) or {}).get("mode", "default"))
    return jsonify(ok=True)


@app.post("/_test/new-analysis/<case_id>")
def new_analysis(case_id):
    with app.app_context():
        result = fixture.seed(case_id)
    return jsonify(id=result["id"])


if __name__ == "__main__":
    try:
        reset()
        print("Temporary decision UI fixture ready on 5059; external model disabled", flush=True)
        app.run(port=5059, debug=False, use_reloader=False)
    finally:
        fixture.doCleanups()
