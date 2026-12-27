"""Read operations for the manager's queue and case card."""

import sqlite3
from functools import wraps

from flask import Blueprint, current_app, jsonify, render_template, request

from .analysis import get_analyses, run_analysis
from .context import ContextError
from .db import get_db
from .decisions import get_decision, history_lines, save_decision
from .errors import AnalysisError
from .prompt import build_prompt


bp = Blueprint("cases", __name__)


def manager_only(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        # This app is a local manager workspace, not an authenticated public API.
        if request.headers.get("X-Role", "manager") != "manager":
            return jsonify(error={"code": "FORBIDDEN", "message": "Операция доступна только менеджеру."}), 403
        return view(*args, **kwargs)
    return wrapped


@bp.get("/")
def index():
    return render_template("index.html", development=current_app.debug)


@bp.get("/api/cases/<case_id>/prompt-preview")
@manager_only
def prompt_preview(case_id):
    if not current_app.debug:
        return jsonify(error={"code": "NOT_FOUND", "message": "Ресурс не найден."}), 404
    return jsonify(build_prompt(case_id))


@bp.errorhandler(ContextError)
def context_error(error):
    return jsonify(error={"code": error.code, "message": error.message}), error.status


@bp.errorhandler(AnalysisError)
def analysis_error(error):
    return jsonify(error={"code": error.code, "message": error.message}), error.status


@bp.post("/api/cases/<case_id>/analyze")
@manager_only
def analyze_case(case_id):
    if request.get_data() and request.get_json(silent=True) != {}:
        return jsonify(error={"code": "REQUEST_BODY_INVALID", "message": "Контекст анализа собирает сервер. Тело запроса должно быть пустым или {}."}), 400
    return jsonify(analysis=run_analysis(case_id))


@bp.get("/api/cases/<case_id>/analyses")
@manager_only
def analysis_history(case_id):
    return jsonify(analyses=get_analyses(case_id))


@bp.post("/api/cases/<case_id>/decision")
@manager_only
def decide_case(case_id):
    return jsonify(save_decision(case_id, request.get_json(silent=True)))


@bp.get("/api/cases")
@manager_only
def list_cases():
    rows = get_db().execute(
        """SELECT case_id, opened_at, order_number, subject, status
           FROM cases ORDER BY opened_at, case_id"""
    ).fetchall()
    return jsonify(cases=[dict(row) for row in rows])


@bp.get("/api/cases/<case_id>")
@manager_only
def case_card(case_id):
    connection = get_db()
    case = connection.execute(
        "SELECT * FROM cases WHERE case_id = ?", (case_id,)
    ).fetchone()
    if case is None:
        return jsonify(error={
            "code": "CASE_NOT_FOUND", "message": "Обращение не найдено.",
        }), 404

    order_number = case["order_number"]
    order = dict(connection.execute(
        "SELECT * FROM orders WHERE order_number = ?", (order_number,)
    ).fetchone())
    order["items"] = [dict(row) for row in connection.execute(
        "SELECT * FROM order_items WHERE order_number = ? ORDER BY line_id",
        (order_number,),
    )]
    # This is order history, not a conclusion that the current case is a duplicate.
    # Do not invent a case or item relationship absent from the imported data.
    history = connection.execute(
        """SELECT record_id, order_number, case_id, line_id, manager_decision_id,
                  opened_at, closed_at, status, reason_code, summary,
                  authorization_reference
           FROM return_history WHERE order_number = ?
           ORDER BY opened_at, record_id""",
        (order_number,),
    ).fetchall()
    analyses = get_analyses(case_id)
    decision = get_decision(case_id)
    return jsonify(case=dict(case), order=order,
                   return_history=[{**dict(row), "item_line_ids": sorted(history_lines(row))} for row in history],
                   agent_result=analyses[0] if analyses else None,
                   manager_decision=decision)


@bp.errorhandler(sqlite3.DatabaseError)
def database_error(error):
    # Keep database paths and SQL details out of browser responses.
    return jsonify(error={
        "code": "DATABASE_UNAVAILABLE",
        "message": "Не удалось прочитать базу данных. Проверьте её доступность "
                   "и выполните команду init-db, если база ещё не создана.",
    }), 503
