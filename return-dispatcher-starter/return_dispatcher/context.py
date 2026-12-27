"""Collect the allowlisted business data for a single model request."""

from datetime import date, datetime

from .db import get_db


class ContextError(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _delivery_facts(opened_at, delivered_at):
    try:
        # Use the calendar date recorded in the case, without UTC conversion.
        opened = datetime.fromisoformat(opened_at)
        if opened.tzinfo is None:
            raise ValueError("Case timestamp must include a time zone")
        delivered = date.fromisoformat(delivered_at) if delivered_at is not None else None
    except (ValueError, TypeError):
        raise ContextError("INVALID_DATES", "В обращении или заказе указана некорректная дата.") from None
    days = (opened.date() - delivered).days if delivered is not None else None
    if days is not None and days < 0:
        raise ContextError("INVALID_DATES", "Дата обращения предшествует дате доставки.")
    return {
        "days_since_delivery": days,
        "return_window_days": 14,
        "within_return_window": days <= 14 if days is not None else None,
    }


def build_context(case_id):
    connection = get_db()
    row = connection.execute(
        """SELECT case_id, order_number, opened_at, subject, letter
           FROM cases WHERE case_id = ?""", (case_id,),
    ).fetchone()
    if row is None:
        raise ContextError("CASE_NOT_FOUND", "Обращение не найдено.", 404)
    case = dict(row)
    row = connection.execute(
        "SELECT order_number, delivered_at, status FROM orders WHERE order_number = ?",
        (case["order_number"],),
    ).fetchone()
    if row is None:
        raise ContextError("INCOMPLETE_CONTEXT", "Не найден связанный заказ.")
    order = dict(row)
    order["items"] = [dict(item) for item in connection.execute(
        """SELECT line_id, sku, name, category, quantity, price_rub
           FROM order_items WHERE order_number = ? ORDER BY line_id""",
        (order["order_number"],),
    )]
    if not order["items"]:
        raise ContextError("INCOMPLETE_CONTEXT", "В заказе отсутствуют товарные позиции.")
    history = [dict(record) for record in connection.execute(
        """SELECT record_id, order_number, case_id, line_id, opened_at, closed_at,
                  status, reason_code, summary, authorization_reference
           FROM return_history WHERE order_number = ?
           ORDER BY opened_at, record_id""", (order["order_number"],),
    )]
    return {
        "case": case,
        "order": order,
        "return_history": history,
        "computed_facts": _delivery_facts(case["opened_at"], order["delivered_at"]),
    }
