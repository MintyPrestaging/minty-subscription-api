"""One subscriber = one billing account = one DEFAULT card, any number of saved cards
(Rebecca, 2026-12-12; corrected 2026-12-14).

While ``store.MULTI_BILLING_ACCOUNTS`` is off, every entity the payer pays for is charged to the
account's default card. A card the payer adds is SAVED beside the others - nothing is detached -
and becomes the default only when the account has no card it can charge. Making a card the
default (``billing_accounts.set_default_card``) switches the account and the Stripe customer
default, and an account that is past due has the total amount due charged to it at once
(``dunning.settle_account``), and so does correcting the default card's details once the payer
confirmed it (``payment_methods.update``'s ``charge_due``). A spare card can be removed; the
default never beside a spare, and as the only card only while nothing is billed to it.

The multi-account behaviour is pinned last, with the switch turned on.
"""

from __future__ import annotations

import pytest

from billing.tests.engine.test_billing_accounts import _entity, _user
from billing.tests.engine.test_billing_payment_methods import _card, wallet  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def multi(monkeypatch):
    from billing.services import store

    monkeypatch.setattr(store, "MULTI_BILLING_ACCOUNTS", True)


@pytest.fixture
def retries(monkeypatch):
    """``dunning.settle_account`` recorded instead of charging Stripe."""
    from billing.services import dunning

    calls = []

    def _settle(user_id, group_id):
        calls.append((str(user_id), str(group_id)))
        return {"status": "paid", "attempts": 1, "invoice": "in_1", "reason": None}

    monkeypatch.setattr(dunning, "settle_account", _settle)
    return calls


def _payer():
    return _user(None, "one-card@payer.test")


def _shelf(group_id):
    from billing.services import store

    return {r.stripe_payment_method_id: r.is_default for r in store.cards_in_group(group_id)}


def _confirm(payer, pm_id):
    from billing.services import payment_methods

    return payment_methods._account_for_confirm(payer.id, pm_id, None, None, None)


def _make_default(payer, account, pm_id):
    from billing.services import billing_accounts

    return billing_accounts.set_default_card(payer.id, str(account.id), pm_id)


@pytest.fixture
def owned(monkeypatch):
    """Every ``pm_...`` is the payer's (``_owned`` reads Stripe's customer on the card)."""
    from billing.services import billing_accounts, payment_methods

    def _own(_uid, pm_id):
        return "cus_1", {"id": pm_id, "card": {"exp_month": 12, "exp_year": 2099}}

    monkeypatch.setattr(payment_methods, "_owned", _own)
    monkeypatch.setattr(billing_accounts, "_owned", _own)


# --- adding a card -------------------------------------------------------------------


def test_a_new_card_is_saved_beside_the_default(app, wallet, retries):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old", billing_company="Acme Ltd")
    wallet["methods"] = [_card("pm_old"), _card("pm_new", last4="0341")]
    wallet["default"] = "pm_old"

    result = _confirm(payer, "pm_new")

    assert result.id == account.id
    assert result.stripe_payment_method_id == "pm_old"
    assert _shelf(account.id) == {"pm_old": True, "pm_new": False}
    assert wallet["default"] == "pm_old"
    assert wallet["detached"] == []
    assert retries == []
    assert result.retry is None


def test_adding_detaches_nothing_not_even_a_loose_card(app, wallet, retries):  # noqa: F811
    from billing.services import store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_loose"), _card("pm_new")]

    _confirm(payer, "pm_new")

    assert wallet["detached"] == []


def test_the_first_card_opens_the_account_as_its_default(app, wallet, retries):  # noqa: F811
    from billing.services import payment_methods, store

    payer = _payer()
    wallet["methods"] = [_card("pm_first")]

    account = payment_methods._account_for_confirm(
        payer.id, "pm_first", None, "ap@acme.test", "Acme Ltd"
    )

    assert [g.id for g in store.billing_groups_for_payer(payer.id)] == [account.id]
    assert _shelf(account.id) == {"pm_first": True}
    assert wallet["detached"] == []


def test_a_card_added_to_an_account_whose_card_is_gone_becomes_the_default(
    app, wallet, retries  # noqa: F811
):
    """The account's card is no longer held at Stripe: there is nothing to charge, so the new
    card is the default - and a past-due account is charged on it at once."""
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_gone")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_new")]

    result = _confirm(payer, "pm_new")

    assert result.stripe_payment_method_id == "pm_new"
    assert wallet["default"] == "pm_new"
    assert retries == [(str(payer.id), str(account.id))]
    assert result.retry["status"] == "paid"


def test_a_card_added_beside_an_expired_default_becomes_the_default(app, wallet, retries):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old", exp_year=2020), _card("pm_new")]

    result = _confirm(payer, "pm_new")

    assert result.stripe_payment_method_id == "pm_new"
    assert _shelf(account.id) == {"pm_old": False, "pm_new": True}


def test_naming_the_account_saves_the_card_as_a_spare_too(app, wallet, retries):  # noqa: F811
    from billing.services import payment_methods, store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    result = payment_methods._account_for_confirm(payer.id, "pm_new", str(account.id), None, None)

    assert result.stripe_payment_method_id == "pm_old"
    assert _shelf(account.id) == {"pm_old": True, "pm_new": False}
    assert wallet["detached"] == []


# --- making a card the default ---------------------------------------------------------


def test_set_as_default_switches_the_account_and_the_stripe_default(
    app, wallet, retries, owned  # noqa: F811
):
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_new")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]
    wallet["default"] = "pm_old"

    answer = _make_default(payer, account, "pm_new")

    assert _shelf(account.id) == {"pm_old": False, "pm_new": True}
    assert wallet["default"] == "pm_new"
    assert wallet["detached"] == []
    assert retries == []
    assert answer["retry"] is None


def test_set_as_default_while_past_due_charges_the_amount_due(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_new")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    answer = _make_default(payer, account, "pm_new")

    assert retries == [(str(payer.id), str(account.id))]
    assert answer["retry"]["status"] == "paid"


def test_set_as_default_in_a_silent_grace_charges_it_too(app, wallet, retries, owned):  # noqa: F811
    """Held past due while the processor was failing: no dunning stamp, but the companies
    are past due all the same, and the new default is how they come back."""
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_new")
    entity = _entity(None)
    store.upsert_module_row(entity.id, "PETTY_CASH", payer.id, phase="past_due")
    store.nominate_group_for_entity(entity.id, payer.id, account.id, source="chosen")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    _make_default(payer, account, "pm_new")

    assert retries == [(str(payer.id), str(account.id))]


def test_choosing_the_card_already_default_charges_nothing(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old")]

    answer = _make_default(payer, account, "pm_old")

    assert retries == []
    assert answer["retry"] is None


def test_a_card_that_is_not_saved_cannot_be_made_default(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store
    from billing.services.payment_methods import PaymentMethodError

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old")]

    with pytest.raises(PaymentMethodError) as caught:
        _make_default(payer, account, "pm_other")

    assert caught.value.status == 404
    assert caught.value.message == "That card isn't one of your saved cards."


# --- removing a card -------------------------------------------------------------------


def test_a_spare_card_can_be_removed(app, wallet):  # noqa: F811
    from billing.services import store
    from billing.services.payment_methods import remove

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_spare")
    wallet["methods"] = [_card("pm_old"), _card("pm_spare")]
    wallet["default"] = "pm_old"

    remove(payer.id, "pm_spare")

    assert wallet["detached"] == ["pm_spare"]


def test_the_default_card_is_refused_while_something_is_billed(app, wallet):  # noqa: F811
    from billing.services import store
    from billing.services.payment_methods import PaymentMethodError, remove

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_spare")
    wallet["methods"] = [_card("pm_old"), _card("pm_spare")]
    wallet["default"] = "pm_old"
    wallet["bills_forward"] = True

    with pytest.raises(PaymentMethodError) as caught:
        remove(payer.id, "pm_old")

    assert caught.value.status == 409
    assert caught.value.message == (
        "This is your default card. Make another card your default first, then remove it."
    )
    assert wallet["detached"] == []


def test_the_default_card_is_refused_beside_a_spare_even_when_nothing_is_billed(
    app, wallet  # noqa: F811
):
    """Set another default first (the user, 2026-12-14): a default with spares never goes, and
    nothing is promoted in its place."""
    from billing.services import store
    from billing.services.payment_methods import PaymentMethodError, remove

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_spare")
    wallet["methods"] = [_card("pm_old"), _card("pm_spare")]
    wallet["default"] = "pm_old"

    with pytest.raises(PaymentMethodError) as caught:
        remove(payer.id, "pm_old")

    assert caught.value.status == 409
    assert caught.value.message == (
        "This is your default card. Make another card your default first, then remove it."
    )
    assert wallet["detached"] == []
    assert store.billing_group(account.id).stripe_payment_method_id == "pm_old"


def test_the_only_card_can_go_when_nothing_is_billed(app, wallet):  # noqa: F811
    from billing.services import store
    from billing.services.payment_methods import remove

    payer = _payer()
    store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old")]
    wallet["default"] = "pm_old"

    remove(payer.id, "pm_old")

    assert wallet["detached"] == ["pm_old"]


# --- changing a card's details ("Change card" on the Billing page) ----------------------


def _update(payer, pm_id, **kwargs):
    from billing.services import payment_methods

    return payment_methods.update(payer.id, pm_id, exp_month=1, exp_year=2031, **kwargs)


def test_updating_the_default_while_past_due_charges_the_amount_due(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old")]

    answer = _update(payer, "pm_old", charge_due=True)

    assert wallet["updated"] == [("pm_old", {"exp_month": 1, "exp_year": 2031})]
    assert retries == [(str(payer.id), str(account.id))]
    assert answer["retry"]["status"] == "paid"


def test_updating_without_the_confirm_charges_nothing(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old")]

    answer = _update(payer, "pm_old")

    assert retries == []
    assert answer["retry"] is None


def test_updating_a_spare_card_charges_nothing(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.add_card_to_group(account.id, "pm_spare")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old"), _card("pm_spare")]

    answer = _update(payer, "pm_spare", charge_due=True)

    assert retries == []
    assert answer["retry"] is None


def test_updating_the_default_with_nothing_owed_charges_nothing(app, wallet, retries, owned):  # noqa: F811
    from billing.services import store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old")]

    answer = _update(payer, "pm_old", charge_due=True)

    assert retries == []
    assert answer["retry"] is None


# --- onboarding ------------------------------------------------------------------------


def test_onboarding_with_an_account_makes_the_card_the_default(
    client, app, wallet, retries, monkeypatch  # noqa: F811
):
    """Onboarding's "Change card": the card is saved AND made the default for every entity;
    the old one stays saved."""
    from billing.services import payment_methods, store
    from billing.tests.api.conftest import bearer, post_json

    monkeypatch.setattr(payment_methods, "_owned", lambda _uid, _pm: None)
    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    res = post_json(
        client, "/api/onboarding/billing/accounts", {"payment_method": "pm_new"}, **bearer(payer),
    )

    assert res.status_code == 200
    assert res.json()["default_id"] == "pm_new"
    assert _shelf(account.id) == {"pm_old": False, "pm_new": True}
    assert wallet["default"] == "pm_new"
    assert wallet["detached"] == []


def test_bill_to_is_the_cardholder_name(app, wallet):  # noqa: F811
    from billing.services import portal, store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    wallet["methods"] = [_card("pm_a", name="Jane Cardholder")]

    account = portal.build_billing_accounts(payer.id)["accounts"][0]

    assert account["bill_to_name"] == "Jane Cardholder"


def test_bill_to_falls_back_to_the_payer_without_a_cardholder(app, wallet):  # noqa: F811
    from billing.services import portal, store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    wallet["methods"] = [_card("pm_a", name=None)]

    result = portal.build_billing_accounts(payer.id)

    assert result["accounts"][0]["bill_to_name"] == result["payer"]["name"]
    assert result["payer"]["name"] not in ("", "Success")


def test_the_accounts_read_shows_the_oldest_account_only(app, wallet):  # noqa: F811
    """A payer who opened several accounts before the rule is shown ONE - the oldest, the one
    every company was merged onto - so no screen can draw a list of accounts (2026-12-14)."""
    from billing.services import portal, store

    payer = _payer()
    from datetime import timedelta

    from django.utils import timezone
    from minty_db.models import PayerBillingGroup

    oldest = store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    # One transaction stamps both alike; the real accounts were opened days apart.
    PayerBillingGroup.objects.filter(id=oldest.id).update(
        created_at=timezone.now() - timedelta(days=60)
    )
    store.create_billing_account(payer.id, "pm_b", billing_company="Failed")
    wallet["methods"] = [_card("pm_a"), _card("pm_b", last4="0341")]

    accounts = portal.build_billing_accounts(payer.id)["accounts"]

    assert [a["id"] for a in accounts] == [str(oldest.id)]


def test_the_messages_name_the_card_not_an_account(app):
    """Every refusal the payer reads is worded for one card (2026-12-14)."""
    from billing.services import payment_methods, store
    from billing.services.payment_methods import PaymentMethodError

    assert store.say("the account words", "the card words") == "the card words"
    with pytest.raises(PaymentMethodError) as exc:
        payment_methods._require_account(None, None, None)
    assert exc.value.message == "Add your email for invoices, then save the card."
    assert "billing account" not in exc.value.message


def test_the_invoice_bills_the_cardholder(app, monkeypatch):
    """The invoice PDF's "Bill to" is the cardholder, as 08-B's - never the account's label."""
    from billing.services import payment_methods
    from billing.tests.engine.test_invoice_document import (
        ADDRESS,
        _account,
        _document,
        _hkd,
        _invoice,
        _lines,
    )
    from billing.tests.engine.test_invoice_document import _payer as _pdf_payer

    _hkd()
    payer = _pdf_payer()
    account = _account(payer, company="Success")
    monkeypatch.setattr(
        payment_methods,
        "list_for_user",
        lambda user_id: {
            "has_account": True, "default_id": None, "total": 1,
            "methods": [{"id": "pm_charged", "address": ADDRESS, "cardholder": "Jane Chan"}],
        },
    )
    invoice = _invoice(payer, total=28000, billing_group_id=account.id)
    _lines(invoice, (_entity(None, "Acme Ltd"), "Petty Cash", 28000, "full", None))

    assert _document(payer, invoice).bill_to_name == "Jane Chan"


def test_with_multi_accounts_the_read_lists_every_account(app, wallet, multi):  # noqa: F811
    from billing.services import portal, store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    store.create_billing_account(payer.id, "pm_b", billing_company="Failed")
    wallet["methods"] = [_card("pm_a"), _card("pm_b", last4="0341")]

    assert len(portal.build_billing_accounts(payer.id)["accounts"]) == 2


# --- the switch on: today's multi-card behaviour -------------------------------------


def test_with_multi_accounts_a_new_card_is_a_spare(app, wallet, retries, multi):  # noqa: F811
    from billing.services import payment_methods, store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    payment_methods._account_for_confirm(payer.id, "pm_new", str(account.id), None, None)

    assert _shelf(account.id) == {"pm_old": True, "pm_new": False}
    assert wallet["detached"] == []


def datetime_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)
