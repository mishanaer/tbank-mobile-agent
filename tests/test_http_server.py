"""Tests for the private mobile HTTP adapter (100% synthetic fixtures)."""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tbank_mobile import http_server  # noqa: E402
from tbank_mobile.errors import TBankError  # noqa: E402
from tbank_mobile.http_server import MobileBankService, MobileTransferManager  # noqa: E402


TOKEN = "m" * 32
AUTH = {"authorization": f"Bearer {TOKEN}"}
SYNTHETIC_BANK_ID = "400000000002"


class FakeSession:
    def ensure_fresh(self):
        return None

    def ensure_client_session(self):
        return "CLIENT"

    def list_accounts(self):
        return [
            {
                "id": "account-1",
                "name": "Black",
                "accountType": "Current",
                "moneyAmount": {"value": 15000.00, "currency": {"name": "RUB"}},
            }
        ]

    def list_operations(self, account_id, start, end):
        assert account_id is None
        return [
            {
                "operationTime": {"milliseconds": 1_700_000_000_000},
                "type": "Debit",
                "description": "Кофейня",
                "amount": {"value": 320, "currency": {"name": "RUB"}},
                "category": {"name": "Кафе"},
            }
        ]

    def contact_list(self):
        return [{"displayName": "Анна", "phoneNumber": "+7 999 123-45-67"}]

    def payment_templates(self):
        return []

    def resolve_recipient(self, phone):
        assert phone == "+79991234567"
        return [
            {
                "bank_member_id": SYNTHETIC_BANK_ID,
                "masked_fio": "Анна П.",
                "pointer_link_id": "pointer-link",
                "bank_name": "Т-Банк",
                "is_default_bank": True,
                "provider_fields": {
                    "pointerType": "8276",
                    "pointer": "+79991234567",
                    "maskedFIO": "Анна П.",
                    "pointerLinkId": "pointer-link",
                    "bankMemberId": SYNTHETIC_BANK_ID,
                },
            }
        ]

    def ruble_source_accounts(self):
        return [{"id": "account-1", "name": "Black", "balance": 15000.00}]

    def payment_commission(self, body):
        assert body["payParameters"]["moneyAmount"] == 1000.0
        return {"payload": {"commissionInfo": {"commission": {"value": 0}}}}


def _make_service() -> MobileBankService:
    session = FakeSession()
    return MobileBankService(TOKEN, lambda: session)


def test_mobile_status_accounts_and_operations_are_structured():
    service = _make_service()

    status, payload = service.dispatch("GET", "/v1/auth/status", AUTH)
    assert status == 200
    assert payload["data"]["authenticated"] is True

    status, payload = service.dispatch("GET", "/v1/accounts", AUTH)
    assert status == 200
    assert payload["data"]["accounts"][0]["label"] == "Black"
    assert payload["data"]["accounts"][0]["balance"]["amount"] == 15000.00

    status, payload = service.dispatch("GET", "/v1/operations", AUTH)
    assert status == 200
    operation = payload["data"]["transactions"][0]
    assert operation["merchant"] == "Кофейня"
    assert operation["amount"]["amount"] == -320
    assert payload["data"] | {
        "count": 1,
        "period_days": 30,
        "total": 1,
        "offset": 0,
        "page_size": 50,
        "has_more": False,
        "next_offset": None,
    } == payload["data"]


def test_mobile_operations_support_30_day_pagination():
    end = 1_800_000_000_000

    class ManyOperationsSession(FakeSession):
        def __init__(self):
            self.period = None

        def list_operations(self, account_id, start, requested_end):
            assert account_id is None
            self.period = (start, requested_end)
            operations = [
                {
                    "operationTime": {"milliseconds": end - index * 60_000},
                    "type": "Debit",
                    "description": f"Покупка {index}",
                    "amount": {"value": index + 1, "currency": {"name": "RUB"}},
                }
                for index in range(73)
            ]
            operations.reverse()
            return [None, *operations]

    with patch.object(http_server.time, "time", lambda: end / 1000):
        session = ManyOperationsSession()
        paged_service = MobileBankService(TOKEN, lambda: session)

        status, payload = paged_service.dispatch(
            "GET", "/v1/operations?days=7&offset=50&page_size=20", AUTH
        )

        assert status == 200
        data = payload["data"]
        assert session.period == (end - 7 * 24 * 60 * 60 * 1000, end)
        assert data["period_days"] == 7
        assert data["total"] == 73
        assert data["offset"] == 50
        assert data["page_size"] == 20
        assert data["count"] == 20
        assert data["transactions"][0]["merchant"] == "Покупка 50"
        assert data["has_more"] is True
        assert data["next_offset"] == 70

        status, payload = paged_service.dispatch(
            "GET", "/v1/operations?days=7&offset=70&page_size=20", AUTH
        )
        assert status == 200
        assert payload["data"]["count"] == 3
        assert payload["data"]["has_more"] is False
        assert payload["data"]["next_offset"] is None


def test_mobile_operations_reject_invalid_pagination():
    service = _make_service()
    cases = [
        ("days=0", "INVALID_DAYS"),
        ("days=31", "INVALID_DAYS"),
        ("days=week", "INVALID_DAYS"),
        ("offset=-1", "INVALID_OFFSET"),
        ("offset=next", "INVALID_OFFSET"),
        ("page_size=0", "INVALID_PAGE_SIZE"),
        ("page_size=51", "INVALID_PAGE_SIZE"),
        ("page_size=many", "INVALID_PAGE_SIZE"),
    ]
    for query, code in cases:
        status, payload = service.dispatch("GET", f"/v1/operations?{query}", AUTH)
        assert status == 400
        assert payload["error"]["code"] == code


def test_mobile_prepare_resolves_saved_contact_and_requires_one_time_confirm():
    service = _make_service()
    status, payload = service.dispatch(
        "POST",
        "/v1/transfers/prepare",
        AUTH,
        json.dumps({"contact": "Анна", "amount": 1000}).encode(),
    )
    assert status == 200
    preview = payload["data"]
    assert preview["destination"] == "Анна П. · Т-Банк"
    assert preview["phone"].endswith("45-67")
    assert preview["commission"] == "0 ₽"
    assert preview["submitted"] is False
    assert preview["confirmation_token"]


def test_mobile_prepare_accepts_explicit_phone_and_masks_phone_label():
    session = FakeSession()
    manager = MobileTransferManager(lambda: session, token_factory=lambda: "contact-token")

    preview = manager.prepare(
        {"contact": "Anna", "phone": "+7 999 123-45-67", "amount": 1000}
    )
    assert preview["contact"] == "Anna"
    assert preview["phone"].endswith("45-67")
    assert preview["confirmation_token"] == "contact-token"

    masked_preview = manager.prepare({"contact": "+7 999 123-45-67", "amount": 1000})
    assert masked_preview["contact"] == "+7 ••• •••-45-67"
    assert "999" not in masked_preview["contact"]


def test_mobile_confirm_rechecks_preview_and_submits_once():
    session = FakeSession()
    manager = MobileTransferManager(lambda: session, token_factory=lambda: "one-time-token")
    preview = manager.prepare({"contact": "Анна", "amount": 1000})

    class Upstream:
        calls = []

        @classmethod
        def _do_transfer(cls, *args):
            cls.calls.append(args)
            return "Отправлено 1000 RUB → +79991234567 (Анна П.). paymentId=payment-1"

    with patch.object(http_server, "_upstream_server", lambda: Upstream):
        result = manager.confirm(preview["confirmation_token"])
        assert result["submitted"] is True
        assert len(Upstream.calls) == 1
        try:
            manager.confirm(preview["confirmation_token"])
            raise AssertionError("second confirm must fail")
        except TBankError as err:
            assert err.code == "CONFIRMATION_INVALID"


def test_mobile_confirm_accepts_fresh_pointer_route_for_same_recipient():
    session = FakeSession()
    calls = 0

    def rotating_recipient(phone):
        nonlocal calls
        calls += 1
        candidate = FakeSession().resolve_recipient(phone)[0]
        candidate["pointer_link_id"] = f"one-time-route-{calls}"
        return [candidate]

    session.resolve_recipient = rotating_recipient
    manager = MobileTransferManager(lambda: session, token_factory=lambda: "rotating-token")
    preview = manager.prepare({"contact": "Анна", "amount": 1000})

    class Upstream:
        calls = []

        @classmethod
        def _do_transfer(cls, *args):
            cls.calls.append(args)
            return "Отправлено 1000 RUB"

    with patch.object(http_server, "_upstream_server", lambda: Upstream):
        result = manager.confirm(preview["confirmation_token"])
        assert result["submitted"] is True
        assert Upstream.calls[0][6] == "one-time-route-2"


def test_mobile_confirm_surfaces_safe_internal_bank_error():
    session = FakeSession()
    manager = MobileTransferManager(lambda: session, token_factory=lambda: "failed-token")
    preview = manager.prepare({"contact": "Анна", "amount": 1000})

    class Upstream:
        @classmethod
        def _do_transfer(cls, *args):
            return (
                "Перевод НЕ выполнен: INTERNAL_ERROR: REF-0001 - "
                "По техническим причинам сервис недоступен. Попробуйте позднее.\n"
                "Запрос не прошёл, деньги на месте."
            )

    with patch.object(http_server, "_upstream_server", lambda: Upstream):
        try:
            manager.confirm(preview["confirmation_token"])
            raise AssertionError("expected TBankError")
        except TBankError as error:
            assert error.code == "INTERNAL_ERROR"
            assert "техническом сбое" in str(error)
            assert "REF-0001" in str(error)
            assert "Перевод НЕ выполнен" not in str(error)


def test_mobile_confirm_rejects_changed_stable_recipient():
    session = FakeSession()
    calls = 0

    def changed_recipient(phone):
        nonlocal calls
        calls += 1
        candidate = FakeSession().resolve_recipient(phone)[0]
        if calls > 1:
            candidate["masked_fio"] = "Другой П."
        return [candidate]

    session.resolve_recipient = changed_recipient
    manager = MobileTransferManager(lambda: session, token_factory=lambda: "changed-token")
    preview = manager.prepare({"contact": "Анна", "amount": 1000})

    class Upstream:
        @classmethod
        def _do_transfer(cls, *args):
            raise AssertionError("money submission must not be reached")

    with patch.object(http_server, "_upstream_server", lambda: Upstream):
        try:
            manager.confirm(preview["confirmation_token"])
            raise AssertionError("expected PREVIEW_CHANGED")
        except TBankError as error:
            assert error.code == "PREVIEW_CHANGED"


def test_mobile_transfer_limit_is_enforced_before_money():
    service = _make_service()
    status, payload = service.dispatch(
        "POST",
        "/v1/transfers/prepare",
        AUTH,
        json.dumps({"contact": "Анна", "amount": 10001}).encode(),
    )
    assert status == 400
    assert payload["error"]["code"] == "TRANSFER_LIMIT_EXCEEDED"


def test_missing_mobile_session_is_reported_as_login_required():
    def missing():
        raise RuntimeError("no session")

    service = MobileBankService(TOKEN, missing)
    status, payload = service.dispatch("GET", "/v1/auth/status", AUTH)
    assert status == 200
    assert payload["data"] == {"authenticated": False, "status": "login_required"}


def main() -> int:
    tests = [
        test_mobile_status_accounts_and_operations_are_structured,
        test_mobile_operations_support_30_day_pagination,
        test_mobile_operations_reject_invalid_pagination,
        test_mobile_prepare_resolves_saved_contact_and_requires_one_time_confirm,
        test_mobile_prepare_accepts_explicit_phone_and_masks_phone_label,
        test_mobile_confirm_rechecks_preview_and_submits_once,
        test_mobile_confirm_accepts_fresh_pointer_route_for_same_recipient,
        test_mobile_confirm_surfaces_safe_internal_bank_error,
        test_mobile_confirm_rejects_changed_stable_recipient,
        test_mobile_transfer_limit_is_enforced_before_money,
        test_missing_mobile_session_is_reported_as_login_required,
    ]
    for fn in tests:
        fn()
        print(f"  {fn.__name__}: ok")
    print("\nOK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
