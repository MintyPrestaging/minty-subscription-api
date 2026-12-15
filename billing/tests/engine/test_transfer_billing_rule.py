"""The handover billing rule (the owner, 2026-12-15): WHEN the incoming payer pays for the days
after the outgoing payer's money runs out, and on which invoice.

* PT (paid-through, where A's money ends) ON OR AFTER B's next billing date: nothing at accept;
  B's renewal of the period containing PT carries a prorated line, PT -> that period's end.
* PT BEFORE it: charged at accept, PT -> B's next billing date.
* B with no billing cycle (or a card that has never collected): parked, and ``collect_due``
  takes it on PT, as before.

The owner's test of 14 Dec 2026: A paid M44 to 9 Jan; Jayden (B) is billed on the 23rd; the
23 Dec renewal (23 Dec - 23 Jan) carries 9 Jan - 23 Jan = 400 x 14/31 = HKD 180.65.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

NOW = datetime(2026, 12, 14, 9, tzinfo=UTC)           # the accept
PT = datetime(2027, 1, 9, tzinfo=UTC)                 # A's money runs out
B_ANCHOR = datetime(2026, 11, 23, tzinfo=UTC)         # B is billed on the 23rd
B_NEXT = datetime(2026, 12, 23, tzinfo=UTC)           # B's next billing date
B_PERIOD_END = datetime(2027, 1, 23, tzinfo=UTC)


# --- charge_timing: which case ---------------------------------------------------------


class _Card:
    def __init__(self, paid_through):
        self.paid_through = paid_through


def _timing(monkeypatch, *, anchor, at, now=NOW, card=_Card(B_NEXT)):
    from billing.services import store, transfers

    monkeypatch.setattr(store, "billing_cycle_for_user", lambda uid: (anchor, "hkd"))
    return transfers.charge_timing("b", at, now, group=card)


def test_paid_after_the_next_billing_date_rides_the_renewal(monkeypatch):
    """Case 1, the owner's example: 9 Jan is after 23 Dec. Charged on the 23 Dec renewal."""
    assert _timing(monkeypatch, anchor=B_ANCHOR, at=PT) == ("renewal", B_NEXT)


def test_the_billed_on_the_20th_example_is_case_1_too(monkeypatch):
    """The decision of 2026-12-15: the next billing date is counted from the accept (20 Dec),
    and 9 Jan is after it - the 20 Dec renewal carries 9 Jan - 20 Jan."""
    anchor = datetime(2026, 11, 20, tzinfo=UTC)
    card = _Card(datetime(2026, 12, 20, tzinfo=UTC))
    assert _timing(monkeypatch, anchor=anchor, at=PT, card=card) == (
        "renewal", datetime(2026, 12, 20, tzinfo=UTC)
    )


def test_paid_before_the_next_billing_date_is_charged_at_accept(monkeypatch):
    """Case 2: A paid to 18 Dec, B billed on the 20th - charged now, 18 Dec -> 20 Dec."""
    anchor = datetime(2026, 11, 20, tzinfo=UTC)
    at = datetime(2026, 12, 18, tzinfo=UTC)
    card = _Card(datetime(2026, 12, 20, tzinfo=UTC))
    assert _timing(monkeypatch, anchor=anchor, at=at, card=card) == ("now", NOW)


def test_paid_to_the_next_billing_date_itself_is_a_full_renewal_line(monkeypatch):
    """Nothing is owed before 23 Dec; the 23 Dec renewal bills the whole period."""
    assert _timing(monkeypatch, anchor=B_ANCHOR, at=B_NEXT) == ("renewal", B_NEXT)


def test_a_lapsed_window_is_charged_at_accept(monkeypatch):
    assert _timing(monkeypatch, anchor=B_ANCHOR, at=NOW - timedelta(days=3)) == ("now", NOW)


def test_no_billing_cycle_keeps_the_charge_on_the_paid_up_date(monkeypatch):
    """The decision of 2026-12-15: B's cycle starts on PT, with a full charge that day."""
    assert _timing(monkeypatch, anchor=None, at=PT) == ("paid_through", PT)


def test_a_card_that_has_never_collected_keeps_it_on_the_paid_up_date(monkeypatch):
    """``due_renewals`` skips a card with no ``paid_through``, so no renewal would carry it."""
    assert _timing(monkeypatch, anchor=B_ANCHOR, at=PT, card=_Card(None)) == ("paid_through", PT)


# --- the renewal carries Case 1 (real store) -------------------------------------------


def _handed_over(*, collect_at=PT, anchor=B_ANCHOR, card_paid_through=B_NEXT, other=True,
                 price=40000):
    """B's card, renewing on the 23rd, with a company handed over to them whose first charge
    is parked on ``collect_at`` - and, with ``other``, a company of B's own on the same card."""
    from minty_db.models import SubscriptionTransfer

    from billing.services import store
    from billing.tests.engine.conftest import make_entity, make_user, seed_currency, seed_plan

    seed_plan("PAYMENT_REQUEST", price, display_name="Payment Request")
    hkd = seed_currency("HKD")
    a = make_user(f"a-{uuid.uuid4().hex[:6]}@payer.test")
    b = make_user(f"b-{uuid.uuid4().hex[:6]}@payer.test")
    group = store.create_billing_account(b.id, "pm_b")
    store.upsert_customer_mapping(b.id, f"cus_{uuid.uuid4().hex[:8]}")
    store.start_billing_cycle(b.id, anchor, "hkd")
    if card_paid_through is not None:
        store.set_group_paid_through(group.id, card_paid_through)
    handed = make_entity(b, name="M44", currency=hkd, modules=("PAYMENT_REQUEST",))
    store.nominate_group_for_entity(handed.id, b.id, group.id)
    store.upsert_module_row(handed.id, "PAYMENT_REQUEST", b.id, phase="active")
    own = None
    if other:
        own = make_entity(b, name="Jayden Co", currency=hkd, modules=("PAYMENT_REQUEST",))
        store.nominate_group_for_entity(own.id, b.id, group.id)
        store.upsert_module_row(own.id, "PAYMENT_REQUEST", b.id, phase="active")
    offer = SubscriptionTransfer.objects.create(
        entity_id=handed.id, from_user_id=a.id, to_user_id=b.id, status="accepted",
        expires_at=NOW + timedelta(days=7), collect_at=collect_at,
    )
    return b, handed, own, store.billing_group(group.id), offer


def test_the_renewal_carries_the_unpaid_days_as_one_prorated_line(db):
    """The owner's 14 Dec test: 9 Jan - 23 Jan on the 23 Dec renewal = HKD 180.65; B's own
    company is billed in full beside it, as ever."""
    from billing.services import renewals
    from billing.services.billing import Period

    b, handed, own, group, _offer = _handed_over()

    invoice = renewals.build_renewal(b.id, Period(B_NEXT, B_PERIOD_END), group_id=group.id)

    by_entity = {line.entity_id: line for line in invoice.lines}
    line = by_entity[str(handed.id)]
    assert line.amount == 18065
    assert line.kind == "remaining"
    assert line.period_start == PT and line.period_end == B_PERIOD_END
    assert line.unit_amount == 40000
    assert by_entity[str(own.id)].amount == 40000
    assert invoice.total == 58065


def test_the_billed_on_the_20th_renewal_carries_hkd_141_94(db):
    from billing.services import renewals
    from billing.services.billing import Period

    anchor = datetime(2026, 11, 20, tzinfo=UTC)
    nbd = datetime(2026, 12, 20, tzinfo=UTC)
    b, handed, _own, group, _offer = _handed_over(anchor=anchor, card_paid_through=nbd,
                                                  other=False)

    invoice = renewals.build_renewal(
        b.id, Period(nbd, datetime(2027, 1, 20, tzinfo=UTC)), group_id=group.id
    )

    assert [(line.entity_id, line.amount) for line in invoice.lines] == [(str(handed.id), 14194)]


def test_the_period_after_is_billed_in_full(db):
    from billing.services import renewals
    from billing.services.billing import Period

    b, handed, _own, group, offer = _handed_over(other=False)
    offer.collect_at = None                         # closed by the 23 Dec renewal
    offer.save(update_fields=["collect_at"])

    invoice = renewals.build_renewal(
        b.id, Period(B_PERIOD_END, datetime(2027, 2, 23, tzinfo=UTC)), group_id=group.id
    )

    assert [(line.entity_id, line.amount, line.kind) for line in invoice.lines] == [
        (str(handed.id), 40000, "full")
    ]


def test_the_quote_says_when_and_how_much(db, monkeypatch):
    """The accept screen's figure is the renewal line's, from the accept's own rule."""
    from billing.services import clock, store, transfers

    b, handed, _own, group, _offer = _handed_over(other=False)
    monkeypatch.setattr(clock, "now", lambda: NOW)
    monkeypatch.setattr(store, "paid_through_for_entity", lambda _e: PT)

    quote = transfers.quote_transfer(handed.id, to_user_id=b.id, group=group)

    assert quote["charge_when"] == "renewal"
    assert quote["charge_on"] == B_NEXT
    assert quote["amount"] == 18065
    assert (quote["covers_from"], quote["covers_to"]) == (PT, B_PERIOD_END)


def _raise(b, group, period, lines_of, *, status):
    """The renewal's invoice as the gateway leaves it: reserved, then settled."""
    from billing.services import renewals, store

    key = renewals.period_key(b.id, period, group.id)
    record = store.reserve_invoice(
        payer_user_id=b.id, stripe_customer_id="cus_b", period=period, currency="hkd",
        lines=lines_of, idempotency_key=key, billing_group_id=group.id,
    )
    store.settle_invoice(record.id, external_id=f"in_{uuid.uuid4().hex[:8]}", status=status)
    return key, store.invoice_for_key(key)


@pytest.mark.parametrize("status", ["paid", "open"])
def test_a_raised_renewal_closes_the_parked_charge(db, status):
    """Raised, paid or declined: from here the window is the renewal's, and a decline is
    chased by its dunning with the line on it - never charged again on 9 Jan."""
    from billing.services import renewals, store
    from billing.services.billing import Period

    b, handed, _own, group, offer = _handed_over()
    period = Period(B_NEXT, B_PERIOD_END)
    invoice = renewals.build_renewal(b.id, period, group_id=group.id)
    key, record = _raise(b, group, period, invoice.lines, status=status)

    renewals._close_handovers(b.id, group, period, key)
    renewals._close_handovers(b.id, group, period, key)    # a second pass changes nothing
    offer.refresh_from_db()

    assert offer.collect_at is None
    assert offer.charge_invoice_id == record.external_id
    assert offer.quoted_amount == 18065
    assert store.entities_awaiting_handover(b.id, period) == set()


def test_a_draft_does_not_close_it_yet(db):
    from billing.services import renewals, store
    from billing.services.billing import Period

    b, _handed, _own, group, offer = _handed_over()
    period = Period(B_NEXT, B_PERIOD_END)
    invoice = renewals.build_renewal(b.id, period, group_id=group.id)
    key = renewals.period_key(b.id, period, group.id)
    store.reserve_invoice(payer_user_id=b.id, stripe_customer_id="cus_b", period=period,
                          currency="hkd", lines=invoice.lines, idempotency_key=key,
                          billing_group_id=group.id)

    renewals._close_handovers(b.id, group, period, key)
    offer.refresh_from_db()

    assert offer.collect_at is not None


def _charges(monkeypatch):
    from billing.services import checkout

    taken: list = []

    def _bill(entity_id, payer_user_id, customer_id, codes, *, at, idempotency_key,
              keep_open=False):
        taken.append(at)
        return {"paid": True, "period_end": B_PERIOD_END, "invoice_id": "in_x",
                "amount": 18065, "currency": "HKD", "anchor": B_ANCHOR, "reason": None}

    monkeypatch.setattr(checkout, "_bill_transfer_in_house", _bill)
    monkeypatch.setattr(
        "billing.services.access_sweep.sweep_expired_module_access",
        lambda payer_user_id=None: None,
    )
    return taken


def test_the_paid_up_date_takes_nothing_while_the_renewal_is_still_to_come(db, monkeypatch):
    """The renewal of 23 Dec has not been raised (a held card, a late pass): it carries the
    window when it is. Charging on 9 Jan too would bill the same days twice."""
    from billing.services import transfers

    taken = _charges(monkeypatch)
    _b, _handed, _own, _group, offer = _handed_over()

    transfers.collect_due(PT + timedelta(hours=1))
    offer.refresh_from_db()

    assert taken == []
    assert offer.collect_at is not None


def test_a_renewal_raised_without_the_line_leaves_it_to_the_paid_up_date(db, monkeypatch):
    """Parked under the old rule after B's renewal had already gone out: that invoice does not
    carry it, so it is collected on its own on PT, as before."""
    from billing.services import store, transfers
    from billing.services.billing import Period

    taken = _charges(monkeypatch)
    collect_at = datetime(2026, 12, 9, tzinfo=UTC)           # inside 23 Nov - 23 Dec
    b, _handed, own, group, offer = _handed_over(collect_at=collect_at)
    period = Period(B_ANCHOR, B_NEXT)
    store.set_group_paid_through(group.id, B_NEXT)
    from billing.services.billing import Line

    _raise(b, group, period, [Line(str(own.id), "Jayden Co", "Payment Request", 40000)],
           status="paid")

    transfers.collect_due(collect_at + timedelta(hours=1))
    offer.refresh_from_db()

    assert taken == [collect_at]
    assert offer.collect_at is None


def test_the_company_renews_on_the_renewal_that_carries_it(db):
    """Told 23 Dec - the day it is charged - not 23 Jan."""
    from billing.services import store

    _b, handed, _own, _group, _offer = _handed_over()

    assert store.renewal_date_for_entity(handed.id) == B_NEXT
    assert store.paid_through_for_entity(handed.id) == PT, "access is unchanged"


# --- cancelling after a Case 1 handover (the owner's test of 15 Dec 2026) ---------------
#
# M14 (Payment Request, 280) handed to Jayden, paid to 9 Jan 20:00, cancelled 15 Dec 12:11.
# Access runs to 14 Jan 12:11; the 4.67 extra days are priced at the 31-day period's daily
# rate (23 Dec - 23 Jan): 280 x 4.67 / 31 = HKD 42.22. Pricing them over 23 Dec - 9 Jan
# (17.45 days) charged 74.99.

CANCEL_AT = datetime(2026, 12, 15, 12, 11, tzinfo=UTC)
M14_PT = datetime(2027, 1, 9, 20, tzinfo=UTC)
M14_ACCESS_END = datetime(2027, 1, 14, 12, 11, tzinfo=UTC)


def _cancelled_m14(monkeypatch):
    from billing.services import checkout, clock
    from billing.tests.engine.conftest import stub_module_consent

    b, handed, _own, group, _offer = _handed_over(collect_at=M14_PT, other=False, price=28000)
    monkeypatch.setattr(clock, "now", lambda: CANCEL_AT)
    stub_module_consent(monkeypatch)
    preview = checkout.preview_cancel_module(handed, b, "PAYMENT_REQUEST")
    checkout.cancel_module(handed, b, "PAYMENT_REQUEST")
    return b, handed, group, preview


def test_a_cancel_after_a_handover_prices_the_extension_over_the_full_period(db, monkeypatch):
    from billing.services import checkout, store

    _b, handed, _group, preview = _cancelled_m14(monkeypatch)

    row = store.module_row(handed.id, "PAYMENT_REQUEST")
    assert row.app_access_until == M14_ACCESS_END
    assert row.extension_state == "pending"
    assert row.extension_amount == 4222
    # The dialog quoted the figure that was recorded.
    assert preview["access_end"] == M14_ACCESS_END
    assert preview["amount"] == 4222
    # The invoice line can say what rate the days were charged at.
    assert checkout.pending_extension_terms(row) == (M14_PT, M14_ACCESS_END, 28000)


def test_the_23_dec_renewal_drops_the_handover_line_and_bills_the_extension(db, monkeypatch):
    from billing.services import renewals
    from billing.services.billing import Period

    b, handed, group, _preview = _cancelled_m14(monkeypatch)

    invoice = renewals.build_renewal(b.id, Period(B_NEXT, B_PERIOD_END), group_id=group.id)

    assert [(line.entity_id, line.amount) for line in invoice.lines] == [(str(handed.id), 4222)]
