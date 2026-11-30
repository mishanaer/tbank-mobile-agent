"""Private HTTP adapter for the capture-driven T-Bank mobile API client."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import signal
import threading
import time
import warnings
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from tbank_mobile.errors import TBankError, mask_phone, validate_contact_transfer


MAX_BODY_BYTES = 32 * 1024
PUBLIC_PREVIEW_FIELDS = ("contact", "destination", "phone", "source", "amount", "commission")
STABLE_CONFIRMATION_FIELDS = ("phone", "bank_member_id", "masked_fio", "bank_name", "source_id")
PUBLIC_CONFIRMATION_FIELDS = ("contact", "destination", "source", "amount", "commission")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?7|8)?[\s()\-]*(\d{3})[\s()\-]*(\d{3})[\s\-]*(\d{2})[\s\-]*(\d{2})(?!\d)")


def _bearer(headers: dict[str, str]) -> str:
    value = headers.get("authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


def _upstream_server():
    warnings.filterwarnings(
        "ignore",
        message=r"Field 'lifespan' has an incomplete definition.*",
    )
    from src import server as upstream

    return upstream


def _normalize_phone(value: object) -> str | None:
    raw = str(value or "")
    match = PHONE_RE.search(raw)
    if not match:
        return None
    return "+7" + "".join(match.groups())


def _normalize_text(value: object) -> str:
    return " ".join(re.sub(r"[^a-zа-яё0-9]+", " ", str(value or "").lower()).split())


def _money_value(value: object) -> tuple[float, str]:
    if isinstance(value, dict):
        amount = value.get("value", value.get("amount", 0))
        currency = value.get("currency") or value.get("currencyCode") or "RUB"
        if isinstance(currency, dict):
            currency = currency.get("name") or currency.get("code") or "RUB"
    else:
        amount, currency = value or 0, "RUB"
    try:
        number = float(amount)
    except (TypeError, ValueError):
        number = 0.0
    return number, str(currency or "RUB")


def _money_record(value: object, *, sign: float = 1.0) -> dict[str, Any]:
    amount, currency = _money_value(value)
    amount *= sign
    return {
        "amount": amount,
        "currency": currency,
        "formatted": f"{amount:,.2f} {currency}".replace(",", " ").replace(".00 ", " "),
    }


def _account_label(account: dict[str, Any]) -> str:
    return str(account.get("name") or account.get("accountType") or "Счёт")


def _account_balance(account: dict[str, Any]) -> object:
    return account.get("moneyAmount") or account.get("balance") or {}


def _operation_time(operation: dict[str, Any]) -> int:
    value = operation.get("operationTime") or operation.get("debitingTime") or 0
    if isinstance(value, dict):
        value = value.get("milliseconds") or 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _operation_amount(operation: dict[str, Any]) -> dict[str, Any]:
    money = operation.get("amount") or {}
    sign = -1.0 if str(operation.get("type") or "").lower() == "debit" else 1.0
    amount, currency = _money_value(money)
    return _money_record({"value": abs(amount), "currency": currency}, sign=sign)


def _contact_fields(value: Any, names: list[str], phones: set[str], key: str = "") -> None:
    if isinstance(value, dict):
        for child_key, child in value.items():
            path = f"{key}.{child_key}" if key else str(child_key)
            _contact_fields(child, names, phones, path)
        return
    if isinstance(value, list):
        for child in value:
            _contact_fields(child, names, phones, key)
        return
    if not isinstance(value, str):
        return
    key_normalized = key.lower()
    if any(part in key_normalized for part in ("name", "title", "label", "fio", "description")):
        normalized = _normalize_text(value)
        if normalized:
            names.append(normalized)
    if any(part in key_normalized for part in ("phone", "mobile", "pointer", "msisdn", "number")):
        phone = _normalize_phone(value)
        if phone:
            phones.add(phone)


class UpstreamSessionProvider:
    """Reload the upstream session when login CLI updates session.json."""

    def __init__(self, session_file: Path):
        self.session_file = session_file
        self._mtime_ns = -1

    def __call__(self):
        upstream = _upstream_server()
        try:
            mtime_ns = self.session_file.stat().st_mtime_ns
        except FileNotFoundError:
            mtime_ns = 0
        if mtime_ns != self._mtime_ns:
            upstream._session = None
            self._mtime_ns = mtime_ns
        return upstream._require()


@dataclass(frozen=True)
class PendingMobileTransfer:
    token: str
    expires_at: float
    draft: dict[str, Any]
    preview: dict[str, Any]


class MobileTransferManager:
    def __init__(
        self,
        session_provider: Callable[[], Any],
        *,
        max_amount: float = 10_000,
        confirmation_ttl: int = 120,
        clock: Callable[[], float] = time.monotonic,
        token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
    ):
        self.session_provider = session_provider
        self.max_amount = float(max_amount)
        self.confirmation_ttl = confirmation_ttl
        self.clock = clock
        self.token_factory = token_factory
        self.pending: PendingMobileTransfer | None = None
        self.lock = threading.Lock()

    def _find_phone(self, session: Any, contact: str) -> str:
        direct = _normalize_phone(contact)
        if direct:
            return direct
        query = _normalize_text(contact)
        if not query:
            raise TBankError("CONTACT_NOT_FOUND", "Укажи сохранённый контакт или номер телефона.")
        matches: set[str] = set()
        records: list[Any] = []
        for getter_name in ("contact_list", "payment_templates"):
            try:
                raw_records = getattr(session, getter_name)() or []
                if isinstance(raw_records, dict):
                    nested = next(
                        (
                            raw_records[key]
                            for key in ("contacts", "recipients", "templates", "items", "data", "payload")
                            if isinstance(raw_records.get(key), list)
                        ),
                        None,
                    )
                    records.extend(nested if nested is not None else [raw_records])
                elif isinstance(raw_records, list):
                    records.extend(raw_records)
                else:
                    records.append(raw_records)
            except Exception:
                continue
        for record in records:
            names: list[str] = []
            phones: set[str] = set()
            _contact_fields(record, names, phones)
            if any(query in name or name in query for name in names):
                matches.update(phones)
        if not matches:
            raise TBankError(
                "CONTACT_NOT_FOUND",
                f"Контакт «{contact}» не найден среди сохранённых получателей. Укажи номер телефона.",
            )
        if len(matches) > 1:
            raise TBankError(
                "CONTACT_AMBIGUOUS",
                f"У контакта «{contact}» найдено несколько номеров. Укажи номер явно.",
            )
        return next(iter(matches))

    @staticmethod
    def _choose_recipient(candidates: list[dict[str, Any]], bank: str | None) -> dict[str, Any]:
        if not candidates:
            raise TBankError("CONTACT_NOT_FOUND", "Получатель не найден в Т-Банке или СБП.")
        if bank:
            query = _normalize_text(bank)
            filtered = [c for c in candidates if query in _normalize_text(c.get("bank_name"))]
            if len(filtered) == 1:
                return filtered[0]
            if not filtered:
                raise TBankError("CONTACT_NOT_FOUND", f"У получателя не найден банк «{bank}».")
            candidates = filtered
        defaults = [c for c in candidates if c.get("is_default_bank")]
        if len(defaults) == 1:
            return defaults[0]
        if len(candidates) == 1:
            return candidates[0]
        banks = ", ".join(dict.fromkeys(str(c.get("bank_name") or "Т-Банк") for c in candidates))
        raise TBankError("CONTACT_AMBIGUOUS", f"У получателя несколько банков: {banks}. Укажи банк.")

    @staticmethod
    def _source(session: Any, preference: str | None) -> dict[str, Any]:
        sources = list(session.ruble_source_accounts() or [])
        if not sources:
            raise TBankError("NO_SOURCE_ACCOUNT", "Не найден рублёвый счёт для списания.")
        if preference:
            query = _normalize_text(preference)
            matched = [s for s in sources if query in _normalize_text(f"{s.get('id')} {s.get('name')}")]
            if len(matched) != 1:
                raise TBankError("NO_SOURCE_ACCOUNT", f"Не удалось однозначно выбрать счёт «{preference}».")
            return matched[0]
        return sources[0]

    @staticmethod
    def _commission(session: Any, source_id: str, amount: float, candidate: dict[str, Any]) -> str:
        body = {
            "payParameters": {
                "account": source_id,
                "moneyAmount": amount,
                "currency": "RUB",
                "paymentType": "Transfer",
                "provider": "p2p-anybank",
                "providerFields": candidate.get("provider_fields") or {},
            }
        }
        result = session.payment_commission(body) or {}
        payload = result.get("payload", result) if isinstance(result, dict) else {}
        info = payload.get("commissionInfo", payload) if isinstance(payload, dict) else {}
        fee = info.get("commission") if isinstance(info, dict) else None
        if fee is None and isinstance(payload, dict):
            fee = payload.get("commission")
        amount_value, _ = _money_value(fee)
        return "0 ₽" if amount_value == 0 else f"{amount_value:g} ₽"

    def _preview(self, draft: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        session = self.session_provider()
        session.ensure_client_session()
        phone = _normalize_phone(draft.get("phone")) or self._find_phone(session, draft["contact"])
        candidate = self._choose_recipient(session.resolve_recipient(phone), draft.get("bank"))
        source = self._source(session, draft.get("source"))
        commission = self._commission(session, str(source["id"]), draft["amount"], candidate)
        source_name = str(source.get("name") or source.get("id") or "Счёт")
        hidden = {
            "phone": phone,
            "bank_member_id": str(candidate.get("bank_member_id") or ""),
            "pointer_link_id": str(candidate.get("pointer_link_id") or ""),
            "masked_fio": str(candidate.get("masked_fio") or ""),
            "bank_name": str(candidate.get("bank_name") or "Т-Банк"),
            "source_id": str(source["id"]),
        }
        contact = str(draft["contact"])
        contact_phone = _normalize_phone(contact)
        public = {
            "contact": mask_phone(contact_phone) if contact_phone else contact,
            "destination": f"{hidden['masked_fio']} · {hidden['bank_name']}".strip(" ·"),
            "phone": mask_phone(phone),
            "source": source_name,
            "amount": draft["amount"],
            "commission": commission,
        }
        return public, hidden

    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        plan = validate_contact_transfer(
            contact=payload.get("contact"),
            amount=payload.get("amount"),
            bank=payload.get("bank"),
            source=payload.get("source"),
            message=payload.get("message"),
        )
        if float(plan["amount"]) > self.max_amount:
            raise TBankError("TRANSFER_LIMIT_EXCEEDED", f"Разрешены переводы не более {self.max_amount:g} ₽.")
        draft = {
            "contact": plan["contact"],
            "phone": _normalize_phone(payload.get("phone")) if payload.get("phone") else None,
            "amount": plan["amount"],
            "bank": plan["bank_preference"],
            "source": plan["source_preference"],
            "message": str(plan["message"] or "").strip(),
        }
        with self.lock:
            self.pending = None
            public, hidden = self._preview(draft)
            token = self.token_factory()
            self.pending = PendingMobileTransfer(
                token,
                self.clock() + self.confirmation_ttl,
                draft,
                {**public, **hidden},
            )
            return {
                **public,
                "submitted": False,
                "confirmation_token": token,
                "confirmation_expires_in": self.confirmation_ttl,
                "confirmation_required": True,
            }

    def _take(self, supplied: object) -> PendingMobileTransfer:
        pending = self.pending
        token = str(supplied or "")
        if not pending or not token or not hmac.compare_digest(pending.token, token):
            raise TBankError("CONFIRMATION_INVALID", "Черновик не найден или уже использован.")
        self.pending = None
        if self.clock() > pending.expires_at:
            raise TBankError("CONFIRMATION_EXPIRED", "Время подтверждения истекло. Создай черновик заново.")
        return pending

    def confirm(self, supplied: object) -> dict[str, Any]:
        with self.lock:
            pending = self._take(supplied)
            public_now, hidden_now = self._preview(pending.draft)
            expected = pending.preview
            stable_identity_changed = any(
                hidden_now.get(field) != expected.get(field)
                for field in STABLE_CONFIRMATION_FIELDS
            )
            public_preview_changed = any(
                public_now.get(field) != expected.get(field)
                for field in PUBLIC_CONFIRMATION_FIELDS
            )
            if stable_identity_changed or public_preview_changed:
                raise TBankError("PREVIEW_CHANGED", "Получатель, банк или счёт изменились; перевод отменён.")
            upstream = _upstream_server()
            result = upstream._do_transfer(
                pending.draft["amount"],
                hidden_now["phone"],
                pending.draft.get("message") or "",
                "p2p-anybank",
                hidden_now["bank_member_id"],
                hidden_now["masked_fio"],
                hidden_now["pointer_link_id"],
                hidden_now["source_id"],
                False,
            )
            if result.startswith("ТРЕБУЕТСЯ ПОДТВЕРЖДЕНИЕ"):
                raise TBankError(
                    "PAYMENT_CONFIRMATION_REQUIRED",
                    "Банк запросил второй фактор. Заверши подтверждение в приложении и не повторяй перевод.",
                )
            if result.startswith("ИСХОД НЕИЗВЕСТЕН"):
                raise TBankError("SUBMISSION_STATUS_UNKNOWN", "Исход перевода неизвестен. Не повторяй его до проверки операций.")
            if not result.startswith("Отправлено"):
                code_match = re.search(r"Перевод НЕ выполнен:\s*([A-Z][A-Z0-9_]{2,63})", result)
                reference_match = re.search(
                    r"Перевод НЕ выполнен:\s*[A-Z][A-Z0-9_]{2,63}:\s*([A-Z0-9-]{6,24})\s*-",
                    result,
                )
                bank_code = code_match.group(1) if code_match else "TRANSFER_REJECTED"
                bank_reference = reference_match.group(1) if reference_match else ""
                if bank_code == "INTERNAL_ERROR":
                    message = (
                        "Т-Банк сообщил о техническом сбое. Попробуй позднее. "
                        "Деньги не отправлены."
                    )
                else:
                    message = "Банк отклонил перевод. Деньги не отправлены."
                details = f"\n\nКод банка: {bank_code}"
                if bank_reference:
                    details += f" · {bank_reference}"
                raise TBankError(bank_code, message + details + ".")
            return {
                **public_now,
                "submitted": True,
                "confirmation_consumed": True,
            }

    def cancel(self, supplied: object) -> dict[str, Any]:
        with self.lock:
            pending = self._take(supplied)
            return {
                **{field: pending.preview.get(field) for field in PUBLIC_PREVIEW_FIELDS},
                "cancelled": True,
                "submitted": False,
            }


class MobileBankService:
    def __init__(self, token: str, session_provider: Callable[[], Any], max_transfer: float = 10_000):
        if len(token) < 32:
            raise ValueError("Server token must contain at least 32 characters")
        self.token = token
        self.session_provider = session_provider
        self.transfers = MobileTransferManager(session_provider, max_amount=max_transfer)

    def _authorized(self, headers: dict[str, str]) -> bool:
        return hmac.compare_digest(_bearer(headers), self.token)

    @staticmethod
    def _payload(body: bytes) -> dict[str, Any]:
        if len(body) > MAX_BODY_BYTES:
            raise TBankError("BODY_TOO_LARGE", "Request body is too large.")
        try:
            payload = json.loads(body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise TBankError("INVALID_JSON", "Request body must be valid JSON.") from error
        return payload if isinstance(payload, dict) else {}

    def dispatch(
        self,
        method: str,
        target: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> tuple[int, dict[str, Any]]:
        headers = {key.lower(): value for key, value in (headers or {}).items()}
        parsed = urlparse(target)
        if method == "GET" and parsed.path == "/healthz":
            return 200, {"ok": True, "data": {"status": "ready", "backend": "mobile-api"}}
        if not self._authorized(headers):
            return 401, {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "Unauthorized"}}
        try:
            if method == "GET" and parsed.path == "/v1/auth/status":
                try:
                    session = self.session_provider()
                    session.ensure_client_session()
                    data = {"authenticated": True, "status": "authenticated"}
                except Exception:
                    data = {"authenticated": False, "status": "login_required"}
                return 200, {"ok": True, "data": data}

            session = self.session_provider()
            session.ensure_fresh()
            if method == "GET" and parsed.path == "/v1/accounts":
                accounts = []
                for account in session.list_accounts() or []:
                    if not isinstance(account, dict):
                        continue
                    accounts.append({
                        "label": _account_label(account),
                        "type": str(account.get("accountType") or "account"),
                        "balance": _money_record(_account_balance(account)),
                    })
                return 200, {"ok": True, "data": {"accounts": accounts}}

            if method == "GET" and parsed.path == "/v1/operations":
                query = parse_qs(parsed.query)
                try:
                    days = int(query.get("days", ["30"])[0])
                except (TypeError, ValueError) as error:
                    raise TBankError("INVALID_DAYS", "days должен быть целым числом от 1 до 30.") from error
                try:
                    offset = int(query.get("offset", ["0"])[0])
                except (TypeError, ValueError) as error:
                    raise TBankError("INVALID_OFFSET", "offset должен быть целым неотрицательным числом.") from error
                try:
                    page_size = int(query.get("page_size", ["50"])[0])
                except (TypeError, ValueError) as error:
                    raise TBankError(
                        "INVALID_PAGE_SIZE",
                        "page_size должен быть целым числом от 1 до 50.",
                    ) from error
                if not 1 <= days <= 30:
                    raise TBankError("INVALID_DAYS", "days должен быть целым числом от 1 до 30.")
                if offset < 0:
                    raise TBankError("INVALID_OFFSET", "offset должен быть целым неотрицательным числом.")
                if not 1 <= page_size <= 50:
                    raise TBankError(
                        "INVALID_PAGE_SIZE",
                        "page_size должен быть целым числом от 1 до 50.",
                    )
                end = int(time.time() * 1000)
                start = end - days * 24 * 60 * 60 * 1000
                operations = [
                    operation
                    for operation in (session.list_operations(None, start, end) or [])
                    if isinstance(operation, dict)
                ]
                operations.sort(key=_operation_time, reverse=True)
                rendered = []
                for operation in operations[offset : offset + page_size]:
                    milliseconds = _operation_time(operation)
                    date = datetime.fromtimestamp(milliseconds / 1000).strftime("%d.%m %H:%M") if milliseconds else "Без даты"
                    category = operation.get("category") or {}
                    if isinstance(category, dict):
                        category = category.get("name") or ""
                    rendered.append({
                        "date": date,
                        "merchant": str(operation.get("description") or operation.get("merchant") or "Операция"),
                        "amount": _operation_amount(operation),
                        "category": str(category or ""),
                    })
                total = len(operations)
                next_offset = offset + len(rendered)
                has_more = next_offset < total
                return 200, {
                    "ok": True,
                    "data": {
                        "transactions": rendered,
                        "count": len(rendered),
                        "period_days": days,
                        "total": total,
                        "offset": offset,
                        "page_size": page_size,
                        "has_more": has_more,
                        "next_offset": next_offset if has_more else None,
                    },
                }

            if method == "POST" and parsed.path == "/v1/transfers/prepare":
                result = self.transfers.prepare(self._payload(body))
                return 200, {"ok": True, "data": result}
            if method == "POST" and parsed.path == "/v1/transfers/confirm":
                result = self.transfers.confirm(self._payload(body).get("confirmation_token"))
                return 200, {"ok": True, "data": result}
            if method == "POST" and parsed.path == "/v1/transfers/cancel":
                result = self.transfers.cancel(self._payload(body).get("confirmation_token"))
                return 200, {"ok": True, "data": result}
            return 404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Not found"}}
        except TBankError as error:
            status = 401 if error.code == "AUTH_REQUIRED" else 400
            return status, {"ok": False, "error": error.as_dict()}
        except (ValueError, TypeError):
            return 400, {"ok": False, "error": {"code": "INVALID_REQUEST", "message": "Invalid request"}}
        except Exception as error:
            code = str(getattr(error, "result_code", "") or "")
            if code in {"NO_SESSION", "SESSION_EXPIRED", "REAUTH_REQUIRED"}:
                return 401, {
                    "ok": False,
                    "error": {"code": "AUTH_REQUIRED", "message": "Mobile login required."},
                }
            return 500, {"ok": False, "error": {"code": "MOBILE_BACKEND_ERROR", "message": "Mobile backend failed safely."}}


class _Handler(BaseHTTPRequestHandler):
    service: MobileBankService

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _handle(self) -> None:
        length = int(self.headers.get("content-length", "0") or "0")
        body = self.rfile.read(min(length, MAX_BODY_BYTES + 1)) if length else b""
        status, payload = self.service.dispatch(
            self.command,
            self.path,
            {key: value for key, value in self.headers.items()},
            body,
        )
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle


def _read_token() -> str:
    token_file = os.environ.get("TBANK_SERVER_TOKEN_FILE", "").strip()
    if token_file:
        return Path(token_file).read_text(encoding="utf-8").strip()
    return os.environ.get("TBANK_SERVER_TOKEN", "").strip()


def main() -> None:
    session_file = Path(
        os.environ.get(
            "TBANK_SESSION",
            str(Path.home() / ".local" / "share" / "tbank-mcp" / "session.json"),
        )
    )
    service = MobileBankService(
        _read_token(),
        UpstreamSessionProvider(session_file),
        float(os.environ.get("TBANK_MAX_TRANSFER_RUB", "10000")),
    )
    handler = type("TBankMobileHandler", (_Handler,), {"service": service})
    server = HTTPServer(
        (os.environ.get("TBANK_MOBILE_HOST", "127.0.0.1"), int(os.environ.get("TBANK_MOBILE_PORT", "8081"))),
        handler,
    )

    def stop(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
