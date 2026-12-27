"""Structural validation and business checks that do not interpret free text."""

import json
from pathlib import Path
import re

from flask import current_app
from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .errors import AnalysisError
from .prompt import _read_required, load_schema


def _reject(code, message):
    raise AnalysisError(code, message)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Non-JSON number")


def validate_schema(value, name):
    try:
        schema = load_schema(name)
        Draft202012Validator.check_schema(schema)
    except (OSError, ValueError, SchemaError):
        raise AnalysisError("CONTRACT_UNAVAILABLE", "Не удалось прочитать корректный контракт данных.", 503) from None
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    except ValidationError:
        _reject("INVALID_CONTEXT" if name == "input" else "OUTPUT_SCHEMA_INVALID",
                "Контекст не соответствует входному контракту." if name == "input"
                else "Ответ модели не соответствует выходному контракту.")


def _pointer(context, pointer):
    value = context
    try:
        for raw in pointer.split("/")[1:]:
            if re.search(r"~(?![01])", raw):
                raise ValueError("Invalid JSON Pointer escape")
            token = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(value, list):
                if not re.fullmatch(r"0|[1-9][0-9]*", token):
                    raise ValueError("Invalid array index")
                value = value[int(token)]
            else:
                value = value[token]
    except (IndexError, KeyError, TypeError, ValueError):
        _reject("FACT_SOURCE_INVALID", "Источник факта отсутствует во входном контексте.")
    return value


def parse_result(text, context, secrets=()):
    if any(secret and secret in text for secret in secrets):
        _reject("UNSAFE_MODEL_OUTPUT", "Ответ модели содержит недопустимые служебные данные.")
    try:
        result = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (ValueError, TypeError, RecursionError):
        _reject("OUTPUT_JSON_INVALID", "Модель вернула некорректный JSON.")
    if any(secret and secret in json.dumps(result, ensure_ascii=False) for secret in secrets):
        _reject("UNSAFE_MODEL_OUTPUT", "Ответ модели содержит недопустимые служебные данные.")
    validate_schema(result, "output")
    if result["case_id"] != context["case"]["case_id"]:
        if not ("error" in result and result["case_id"] is None and result["error"]["code"] == "INVALID_INPUT"):
            _reject("CASE_ID_MISMATCH", "Идентификатор ответа не совпадает с анализируемым обращением.")
    if "error" in result:
        code = result["error"]["code"]
        # Model-authored messages are not copied into the API or audit.
        raise AnalysisError("AGENT_" + code, "Агент сообщил об ошибке: " + code + ".", 502)

    for fact in result["facts"]:
        for source in fact["sources"]:
            _pointer(context, source)
    policies = Path(current_app.config["POLICY_DIRECTORY"])
    policy_text = _read_required(policies / "return-policy.md") + "\n" + _read_required(policies / "category-rules.md")
    existing_rules = set(re.findall(r"^## ([PC]-\d+)\.", policy_text, re.MULTILINE))
    rules = {rule["rule_id"] for rule in result["applied_rules"]}
    if not rules <= existing_rules:
        _reject("RULE_REFERENCE_INVALID", "В ответе есть ссылка на отсутствующее правило политики.")
    categories = {item["category"] for item in context["order"]["items"]}
    category_rules = {
        "C-1": "APPAREL", "C-2": "PERSONAL_ELECTRONICS", "C-3": "HOME_GOODS",
        "C-4": "HIGH_VALUE_ELECTRONICS", "C-5": "KITCHEN_APPLIANCES", "C-6": "WEARABLE_ELECTRONICS",
    }
    if any(rule in category_rules and category_rules[rule] not in categories for rule in rules):
        _reject("RULE_CATEGORY_MISMATCH", "Применено правило категории, которой нет в заказе.")

    history = {record["record_id"]: record for record in context["return_history"]}
    for related in result["related_history"]:
        if related["record_id"] not in history:
            _reject("HISTORY_REFERENCE_INVALID", "Указанная запись истории отсутствует в контексте заказа.")
    route = result["route"]
    if route == "DUPLICATE_OR_PROCESSED":
        if not rules.intersection({"P-4", "C-5"}):
            _reject("DUPLICATE_NOT_SUPPORTED", "Для повторности не указано применимое правило.")
        referenced_lines = set()
        for fact in result["facts"]:
            for source in fact["sources"]:
                match = re.match(r"^/order/items/(\d+)(?:/|$)", source)
                if match:
                    referenced_lines.add(context["order"]["items"][int(match[1])]["line_id"])
        for related in result["related_history"]:
            record = history[related["record_id"]]
            if (not record["authorization_reference"] and
                    (not record["closed_at"] or record["status"] == "INFORMATION_PROVIDED")):
                _reject("DUPLICATE_NOT_SUPPORTED", "История не подтверждает закрытое дело с решением или разрешение.")
            if record["line_id"] is not None and referenced_lines and record["line_id"] not in referenced_lines:
                _reject("DUPLICATE_ITEM_MISMATCH", "История относится к другой указанной товарной позиции.")

    expired = context["computed_facts"]["within_return_window"] is False
    if context["computed_facts"]["within_return_window"] is None and route == "RECOMMEND_APPROVE":
        _reject("RETURN_WINDOW_UNKNOWN", "Для рекомендации одобрения необходимо подтвердить дату доставки и срок обращения.")
    if expired and route == "RECOMMEND_APPROVE":
        _reject("RETURN_WINDOW_VIOLATION", "Рекомендация одобрить возврат противоречит сроку обращения.")
    fast_expiry = {"APPAREL", "PERSONAL_ELECTRONICS", "WEARABLE_ELECTRONICS"}
    if expired and categories <= fast_expiry and route not in {"RECOMMEND_DENY", "DUPLICATE_OR_PROCESSED"}:
        _reject("RETURN_WINDOW_PRIORITY", "Не соблюдён приоритет истечения срока для категории товара.")
    if expired and categories <= {"HOME_GOODS", "KITCHEN_APPLIANCES"} and route != "DUPLICATE_OR_PROCESSED":
        expected = "NEED_MORE_INFORMATION" if result["missing_information"] else "RECOMMEND_DENY"
        if route != expected:
            _reject("RETURN_WINDOW_PRIORITY", "Не соблюдён приоритет уточнения сведений или истечения срока.")
    items = context["order"]["items"]
    # No target item is guessed for mixed orders. This condition is unambiguous
    # only when every possible target item independently meets C-4's threshold.
    expensive = all(item["category"] == "HIGH_VALUE_ELECTRONICS" and item["price_rub"] >= 30000 for item in items)
    if expensive and route not in {"MANUAL_REVIEW", "DUPLICATE_OR_PROCESSED"}:
        _reject("MANUAL_REVIEW_REQUIRED", "Стоимость дорогой электроники требует ручного рассмотрения по C-4.")
    return result
