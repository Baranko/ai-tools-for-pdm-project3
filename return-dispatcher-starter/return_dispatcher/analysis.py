"""Run, validate and append an analysis without taking a manager decision."""

import hashlib
import json

from flask import current_app

from .context import ContextError, build_context
from .db import get_db
from .errors import AnalysisError
from .model_client import ModelSettings, complete
from .prompt import build_prompt
from .validation import parse_result, validate_schema


JSON_FIELDS = {
    "facts": "facts_json", "applied_rules": "applied_rules_json",
    "missing_information": "missing_information_json", "questions": "questions_json",
    "uncertainties": "uncertainties_json", "related_history": "related_history_json",
}


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _status(case_id):
    row = get_db().execute("SELECT status FROM cases WHERE case_id=?", (case_id,)).fetchone()
    if row is None:
        raise ContextError("CASE_NOT_FOUND", "Обращение не найдено.", 404)
    return row["status"]


def _require_open(case_id):
    if _status(case_id) != "OPEN":
        raise AnalysisError("ANALYSIS_NOT_ALLOWED", "Анализ разрешён только для открытого обращения.", 409)


def _audit(case_id, event, used_data, details, result_id=None):
    get_db().execute(
        """INSERT INTO audit_log
           (case_id, agent_result_id, event_type, used_data_json, details_json)
           VALUES (?, ?, ?, ?, ?)""",
        (case_id, result_id, event, _json(used_data), _json(details)),
    )


def _read_result(row):
    result = dict(row)
    for name, column in JSON_FIELDS.items():
        result[name] = json.loads(result.pop(column))
    return result


def get_analyses(case_id):
    _status(case_id)
    return [_read_result(row) for row in get_db().execute(
        "SELECT * FROM agent_results WHERE case_id=? ORDER BY id DESC", (case_id,),
    )]


def get_all_analyses():
    """Read every successful version, including repeated analyses of a case."""
    return [_read_result(row) for row in get_db().execute(
        "SELECT * FROM agent_results ORDER BY case_id, id",
    )]


def run_analysis(case_id):
    _require_open(case_id)
    connection = get_db()
    used_data = {}
    try:
        prompt = build_prompt(case_id)
        context = prompt["input"]
        validate_schema(context, "input")
        settings = ModelSettings.from_config(current_app.config)
        if settings.api_key in _json(prompt):
            raise AnalysisError("UNSAFE_CONTEXT", "Контекст содержит недопустимые служебные данные.")
        used_data = {
            "case_id": case_id, "order_number": context["order"]["order_number"],
            "item_line_ids": [item["line_id"] for item in context["order"]["items"]],
            "history_record_ids": [row["record_id"] for row in context["return_history"]],
            "computed_facts": context["computed_facts"],
            "prompt_sha256": hashlib.sha256(_json(prompt["messages"]).encode("utf-8")).hexdigest(),
        }
        with connection:
            _audit(case_id, "ANALYSIS_STARTED", used_data, {})
        text = complete(prompt["messages"], settings)
        result = parse_result(text, context, secrets=(settings.api_key,))
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_open(case_id)
            if build_context(case_id) != context:
                raise AnalysisError("CONTEXT_CHANGED", "Данные обращения изменились во время анализа. Запустите анализ заново.", 409)
            values = {
                "case_id": case_id, "route": result["route"], "rationale": result["rationale"],
                **{column: _json(result[name]) for name, column in JSON_FIELDS.items()},
                "escalation_reason": result["escalation_reason"],
                "customer_draft_md": result["customer_draft_md"],
                "manager_draft_md": result["manager_draft_md"],
            }
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            result_id = connection.execute(
                f"INSERT INTO agent_results ({columns}) VALUES ({placeholders})", tuple(values.values()),
            ).lastrowid
            _audit(case_id, "ANALYSIS_SUCCEEDED", used_data, {"route": result["route"]}, result_id)
        row = connection.execute("SELECT * FROM agent_results WHERE id=?", (result_id,)).fetchone()
        return _read_result(row)
    except (AnalysisError, ContextError) as error:
        with connection:
            _audit(case_id, "ANALYSIS_FAILED", used_data, {"code": error.code})
        raise
