"""Explicit manager decisions, state transitions and one-time authorizations."""

import hashlib
import json
import re
import unicodedata
from uuid import uuid4

from flask import current_app

from .context import ContextError, build_context
from .db import get_db
from .errors import AnalysisError
from .prompt import build_prompt


DECISIONS = {
    "RETURN_AUTHORIZED", "RETURN_DENIED", "AWAITING_INFORMATION", "MANUAL_REVIEW", "CLOSED_AS_DUPLICATE",
}
ROUTE_DECISION = {
    "RECOMMEND_APPROVE": "RETURN_AUTHORIZED", "RECOMMEND_DENY": "RETURN_DENIED",
    "NEED_MORE_INFORMATION": "AWAITING_INFORMATION", "MANUAL_REVIEW": "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED": "CLOSED_AS_DUPLICATE",
}


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _reason_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _fail(code, message, status=422):
    raise AnalysisError(code, message, status)


def _request(payload):
    required = {"agent_result_id", "decision", "summary", "reason_code", "item_line_ids", "facts_confirmed"}
    if not isinstance(payload, dict) or set(payload) != required:
        _fail("DECISION_REQUEST_INVALID", "Заполните все поля решения; дополнительные поля не допускаются.", 400)
    if type(payload["agent_result_id"]) is not int or payload["agent_result_id"] <= 0:
        _fail("DECISION_REQUEST_INVALID", "Укажите версию анализа обращения.", 400)
    if not isinstance(payload["decision"], str) or payload["decision"] not in DECISIONS:
        _fail("DECISION_REQUEST_INVALID", "Выберите допустимое решение менеджера.", 400)
    result = dict(payload)
    for name, limit in (("summary", 4000), ("reason_code", 200)):
        value = payload[name]
        if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
            _fail("DECISION_REQUEST_INVALID", "Укажите код причины и описание обработки.", 400)
        result[name] = value if name == "summary" else value.strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", result["reason_code"]):
        _fail("REASON_CODE_INVALID", "Код причины должен начинаться с латинской буквы и содержать только латинские буквы, цифры и подчёркивание.", 400)
    lines = payload["item_line_ids"]
    if (not isinstance(lines, list) or not all(isinstance(line, str) and 0 < len(line) <= 100 for line in lines)
            or len(lines) != len(set(lines)) or type(payload["facts_confirmed"]) is not bool):
        _fail("DECISION_REQUEST_INVALID", "Проверьте выбранные товары и подтверждение условий возврата.", 400)
    result["item_line_ids"] = sorted(lines)
    secret = current_app.config.get("YANDEX_API_KEY", "")
    if secret and secret in _json(result):
        _fail("UNSAFE_DECISION", "Решение содержит недопустимые служебные данные.")
    return result


def history_lines(record):
    lines = {row["line_id"] for row in get_db().execute(
        "SELECT line_id FROM return_history_items WHERE record_id=?", (record["record_id"],),
    )}
    if record["line_id"] is not None:
        lines.add(record["line_id"])
    return lines


def get_decision(case_id):
    row = get_db().execute(
        "SELECT * FROM manager_decisions WHERE case_id=? ORDER BY id DESC LIMIT 1", (case_id,),
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    history = get_db().execute("SELECT * FROM return_history WHERE manager_decision_id=?", (row["id"],)).fetchone()
    if history is not None:
        result.update(reason_code=history["reason_code"], item_line_ids=sorted(history_lines(history)),
                      authorization_reference=history["authorization_reference"], history_record_id=history["record_id"])
    return result


def _duplicates(context, request):
    targets = set(request["item_line_ids"])
    matches, ambiguous, covered = [], False, set()
    all_lines = {item["line_id"] for item in context["order"]["items"]}
    for record in context["return_history"]:
        if _reason_key(record["reason_code"]) != _reason_key(request["reason_code"]):
            continue
        if not record["authorization_reference"] and (not record["closed_at"] or record["status"] == "INFORMATION_PROVIDED"):
            continue
        lines = history_lines(record)
        if not lines and len(all_lines) == 1:
            # Unambiguous single-item order; imported history is not modified.
            lines = all_lines
        if not lines:
            ambiguous = True
        elif targets.intersection(lines):
            matches.append(record["record_id"])
            covered.update(targets.intersection(lines))
    return matches, ambiguous, covered


def _check_fresh_analysis(case_id, result_id):
    row = get_db().execute(
        "SELECT * FROM agent_results WHERE case_id=? ORDER BY id DESC LIMIT 1", (case_id,),
    ).fetchone()
    if row is None:
        _fail("ANALYSIS_REQUIRED", "Сначала выполните анализ обращения.", 409)
    if row["id"] != result_id:
        _fail("ANALYSIS_STALE", "Появилась другая версия анализа. Откройте карточку заново.", 409)
    audit = get_db().execute(
        "SELECT used_data_json FROM audit_log WHERE agent_result_id=? AND event_type='ANALYSIS_SUCCEEDED' ORDER BY id DESC LIMIT 1",
        (result_id,),
    ).fetchone()
    expected = json.loads(audit["used_data_json"]).get("prompt_sha256") if audit else None
    current = hashlib.sha256(_json(build_prompt(case_id)["messages"]).encode("utf-8")).hexdigest()
    if expected != current:
        _fail("ANALYSIS_CONTEXT_CHANGED", "Данные или инструкции изменились после анализа. Выполните анализ заново.", 409)
    return row


def _save(case_id, payload):
    request = _request(payload)
    connection = get_db()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        case = connection.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
        if case is None:
            raise ContextError("CASE_NOT_FOUND", "Обращение не найдено.", 404)
        previous = get_decision(case_id)
        if previous is not None:
            if (all(previous.get(name) == request[name] for name in (
                "agent_result_id", "decision", "summary", "reason_code", "item_line_ids"))
                    and (request["decision"] != "RETURN_AUTHORIZED" or request["facts_confirmed"])):
                return {"manager_decision": previous, "status": case["status"], "replayed": True}
            _fail("DECISION_ALREADY_SAVED", "Решение по обращению уже сохранено и не может быть изменено повторным запросом.", 409)
        if case["status"] != "OPEN":
            _fail("DECISION_TRANSITION_INVALID", "Решение можно вынести только по открытому обращению.", 409)
        analysis = _check_fresh_analysis(case_id, request["agent_result_id"])
        context = build_context(case_id)
        items = {item["line_id"]: item for item in context["order"]["items"]}
        if not set(request["item_line_ids"]) <= items.keys():
            _fail("DECISION_ITEM_INVALID", "Выбран товар, который не входит в заказ обращения.")
        decision = request["decision"]
        if decision in {"RETURN_AUTHORIZED", "CLOSED_AS_DUPLICATE"} and not request["item_line_ids"]:
            _fail("DECISION_ITEM_REQUIRED", "Для одобрения или подтверждения повторности укажите товары обращения.")
        matches, ambiguous, covered = _duplicates(context, request)
        if decision == "RETURN_AUTHORIZED":
            if not request["facts_confirmed"]:
                _fail("FACTS_CONFIRMATION_REQUIRED", "Менеджер должен подтвердить проверку обязательных сведений и условий возврата.")
            if context["computed_facts"]["within_return_window"] is not True:
                _fail("RETURN_WINDOW_VIOLATION", "Одобрение невозможно: срок истёк или дата доставки неизвестна.")
            if matches:
                _fail("DUPLICATE_AUTHORIZATION", "По выбранным товарам и основанию уже есть закрытое дело или разрешение.", 409)
            if ambiguous:
                _fail("HISTORY_ITEM_AMBIGUOUS", "В истории по этому основанию не определён товар. Требуется ручное рассмотрение.", 409)
        if decision == "CLOSED_AS_DUPLICATE" and (not matches or not set(request["item_line_ids"]) <= covered):
            _fail("DUPLICATE_NOT_CONFIRMED", "История не подтверждает обработанное обращение по выбранным товарам и основанию.")
        decision_id = connection.execute(
            """INSERT INTO manager_decisions (case_id,agent_result_id,decision,summary)
               VALUES (?,?,?,?)""",
            (case_id, analysis["id"], decision, request["summary"]),
        ).lastrowid
        record_id = "RH-" + uuid4().hex.upper()
        authorization = "RA-" + uuid4().hex[:16].upper() if decision == "RETURN_AUTHORIZED" else None
        pending = decision in {"AWAITING_INFORMATION", "MANUAL_REVIEW"}
        now = connection.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
        connection.execute(
            """INSERT INTO return_history
               (record_id,order_number,case_id,line_id,manager_decision_id,opened_at,closed_at,status,reason_code,summary,authorization_reference)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (record_id, case["order_number"], case_id,
             request["item_line_ids"][0] if len(request["item_line_ids"]) == 1 else None,
             decision_id, case["opened_at"], None if pending else now, decision, request["reason_code"],
             request["summary"], authorization),
        )
        connection.executemany(
            "INSERT INTO return_history_items (record_id,order_number,line_id) VALUES (?,?,?)",
            [(record_id, case["order_number"], line) for line in request["item_line_ids"]],
        )
        connection.execute("UPDATE cases SET status=? WHERE case_id=?", (decision, case_id))
        connection.execute(
            """INSERT INTO audit_log (case_id,agent_result_id,manager_decision_id,event_type,
               used_data_json,details_json,previous_status,new_status) VALUES (?,?,?,'MANAGER_DECISION_SAVED',?,?,?,?)""",
            (case_id, analysis["id"], decision_id,
             _json({"order_number": case["order_number"], "item_line_ids": request["item_line_ids"], "reason_code": request["reason_code"]}),
             _json({"decision": decision, "recommendation": analysis["route"],
                    "recommendation_changed": ROUTE_DECISION[analysis["route"]] != decision,
                    "facts_confirmed": request["facts_confirmed"], "related_history": matches}),
             "OPEN", decision),
        )
        return {"manager_decision": get_decision(case_id), "status": decision, "replayed": False}


def save_decision(case_id, payload):
    try:
        return _save(case_id, payload)
    except AnalysisError as error:
        connection = get_db()
        if connection.execute("SELECT 1 FROM cases WHERE case_id=?", (case_id,)).fetchone():
            with connection:
                connection.execute(
                    "INSERT INTO audit_log (case_id,event_type,details_json) VALUES (?,'MANAGER_DECISION_REJECTED',?)",
                    (case_id, _json({"code": error.code})),
                )
        raise
