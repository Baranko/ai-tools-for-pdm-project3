"""Markdown tables of all saved agent responses, grouped by case."""

import html
from itertools import groupby
import json

from .analysis import get_all_analyses


FIELDS = (
    "case_id", "route", "rationale", "facts", "applied_rules",
    "missing_information", "questions", "uncertainties", "escalation_reason",
    "related_history", "customer_draft_md", "manager_draft_md",
)


def _cell(value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    value = html.escape(value, quote=False)
    # Keep model-authored markup as text and prevent extra rows/columns.
    for character in "\\`*_[]|":
        value = value.replace(character, f"&#{ord(character)};")
    return value.replace("\r", "&#13;").replace("\n", "<br>")


def build_analysis_report():
    results = get_all_analyses()
    cases = len({result["case_id"] for result in results})
    sections = [
        "# Сохранённые ответы агента",
        f"Обращений: {cases}. Успешных анализов: {len(results)}.",
        "На каждое обращение приведена одна таблица со всеми сохранёнными версиями ответа. "
        "ID и дата относятся к анализу, а не к окончательному решению менеджера. "
        "Массивы показаны как JSON, null означает отсутствие значения. "
        "Оба черновика содержат исходный Markdown в текстовом виде. "
        "Технические ошибки из журнала не включаются.",
    ]
    if not results:
        sections.append("Сохранённых результатов пока нет.")
    for case_id, versions in groupby(results, key=lambda result: result["case_id"]):
        lines = [
            f"## Обращение {_cell(case_id)}", "",
            "| ID анализа | Дата анализа | Поле | Значение |",
            "|---|---|---|---|",
        ]
        for result in versions:
            for field in FIELDS:
                values = (result["id"], result["created_at"], field, result[field])
                lines.append("| " + " | ".join(_cell(value) for value in values) + " |")
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n"
