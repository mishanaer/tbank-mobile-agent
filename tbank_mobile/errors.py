"""Errors and local input validation for mobile transfer requests."""

from __future__ import annotations

import re


MAX_TRANSFER_RUB = 100_000


class TBankError(RuntimeError):
    """An error with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def mask_phone(phone: str) -> str:
    return f"+7 ••• •••-{phone[-4:-2]}-{phone[-2:]}"


def parse_transfer_amount(value: object) -> float:
    normalized = re.sub(r"\s", "", str(value or "")).replace(",", ".")
    try:
        amount = float(normalized)
    except ValueError as error:
        raise TBankError("INVALID_AMOUNT", "Сумма должна быть числом.") from error

    if amount < 1 or amount > MAX_TRANSFER_RUB:
        raise TBankError("INVALID_AMOUNT", "Сумма перевода должна быть от 1 до 100 000 ₽.")
    if abs(round(amount * 100) - amount * 100) > 1e-7:
        raise TBankError("INVALID_AMOUNT", "В сумме допускается не более двух знаков после запятой.")
    return amount


def _bounded_text(value: object, *, field: str, limit: int, required: bool = False) -> str | None:
    normalized = str(value or "").strip()
    if required and not normalized:
        raise TBankError(f"{field.upper()}_REQUIRED", f"Укажите {field} для подготовки перевода.")
    if len(normalized) > limit:
        raise TBankError("INVALID_TEXT", f"Значение поля {field} слишком длинное.")
    return normalized or None


def validate_contact_transfer(
    *,
    contact: object,
    amount: object,
    bank: object = None,
    source: object = None,
    message: object = None,
) -> dict[str, object]:
    normalized_contact = _bounded_text(contact, field="contact", limit=100, required=True)
    normalized_bank = _bounded_text(bank, field="bank", limit=80)
    normalized_source = _bounded_text(source, field="from", limit=80)
    normalized_message = _bounded_text(message, field="message", limit=200)
    return {
        "contact": normalized_contact,
        "amount": parse_transfer_amount(amount),
        "currency": "RUB",
        "bank_preference": normalized_bank,
        "source_preference": normalized_source,
        "message": normalized_message or "",
    }
