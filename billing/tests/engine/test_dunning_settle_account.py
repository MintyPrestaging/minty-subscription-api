"""Making a card the default while the account is past due charges the TOTAL amount due
(the user, 2026-12-14): every unpaid invoice of the account, oldest first, on the new default.

``settle_account`` is ``retry_now`` with one difference: older unpaid invoices are charged
first, instead of being left to the scheduled run, because the confirm the payer agreed to
named the total (08-B's ``failed_bill``). It stops at the first decline. Every other guard is
``retry_now``'s own - the give-up deadline, the no-card check, the attempt budget.
"""
from __future__ import annotations

from billing.tests.engine.test_dunning_retry_now import (
    CURRENT_INV,
    STALE_INV,
    _Account,
    _wire,
)


def _declines(monkeypatch, calls, declined: set[str]):
    from billing.services import billing_gateway

    def _retry(invoice_id, payment_method=None):
        calls["retried"].append(invoice_id)
        return (invoice_id not in declined), ("card_declined" if invoice_id in declined else "ok")

    monkeypatch.setattr(billing_gateway, "retry_invoice", _retry)


def test_every_unpaid_invoice_is_charged_oldest_first(app, monkeypatch):
    dunning, calls = _wire(
        app, monkeypatch, account=_Account(), invoices=[STALE_INV, CURRENT_INV]
    )

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "paid"
    assert calls["retried"] == ["in_old", "in_now"]
    assert result["settled"] == ["in_old", "in_now"]
    assert calls["ended"] == [("u1", "active")]


def test_a_decline_on_an_older_invoice_stops_the_run(app, monkeypatch):
    dunning, calls = _wire(
        app, monkeypatch, account=_Account(), invoices=[STALE_INV, CURRENT_INV]
    )
    _declines(monkeypatch, calls, {"in_old"})

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "failed"
    assert result["invoice"] == "in_old"
    assert result["reason"] == "card_declined"
    assert calls["retried"] == ["in_old"]
    assert calls["ended"] == []


def test_older_invoices_paid_and_the_current_one_declined_is_a_failure(app, monkeypatch):
    dunning, calls = _wire(
        app, monkeypatch, account=_Account(), invoices=[STALE_INV, CURRENT_INV]
    )
    _declines(monkeypatch, calls, {"in_now"})

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "failed"
    assert result["invoice"] == "in_now"
    assert result["settled"] == ["in_old"]


def test_only_older_debt_is_charged_and_ends_collection(app, monkeypatch):
    """Unlike Pay now, the payer agreed to the total: an older bill alone is charged too, and
    once it is paid nothing is owed."""
    restored: list = []
    dunning, calls = _wire(app, monkeypatch, account=_Account(), invoices=[STALE_INV])
    monkeypatch.setattr(dunning, "_restore_access", lambda uid: restored.append(uid))

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "paid"
    assert calls["retried"] == ["in_old"]
    assert calls["ended"] == [("u1", "active")]
    assert restored == ["u1"]


def test_a_single_unpaid_invoice_is_charged_once(app, monkeypatch):
    dunning, calls = _wire(app, monkeypatch, account=_Account(), invoices=[CURRENT_INV])

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "paid"
    assert calls["retried"] == ["in_now"]
    assert calls["attempts"] == 1


def test_past_the_give_up_deadline_nothing_is_charged(app, monkeypatch):
    from datetime import timedelta

    from billing.tests.engine.test_dunning_retry_now import FAILED_AT

    dunning, calls = _wire(
        app, monkeypatch, account=_Account(started=FAILED_AT - timedelta(days=60)),
        invoices=[STALE_INV, CURRENT_INV],
    )

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "gave_up"
    assert calls["retried"] == []


def test_no_card_charges_nothing_and_spends_no_attempt(app, monkeypatch):
    dunning, calls = _wire(
        app, monkeypatch, account=_Account(), invoices=[STALE_INV, CURRENT_INV], card=None
    )

    result = dunning.settle_account("u1", "g1")

    assert result["status"] == "no_card"
    assert calls["retried"] == []
    assert calls["attempts"] == 0
