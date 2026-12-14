"""Every email button names who it is for (``notify.recipient_hint``, 2026-12-14): accounts-api
compares that with the person signed in (``hub/recipient.py`` there). Also where each button
goes: a failed or recovered payment to the billing page, the setup reminder to the wizard."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import signing

from billing.services import notify

# Minted once with Django's signing; accounts-api's test_email_recipient.py pins the same
# string and reads it. A change of salt or format on either side breaks one of the two.
GOLDEN_KEY = "golden-email-hint-key"
GOLDEN_USER = "00000000-0000-4000-8000-000000000001"
GOLDEN_HINT = ("eyJ1IjoiMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAwMDAxIn0:1xd1WF:"
               "xVTfC6Yxb_fZPzQTpex5ZG5LxM1ER_i6OJDRx_N68k8")
ROOT = "https://app.minty.test"
PAYER = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _origin(settings):
    settings.ACCOUNTS_API_PUBLIC_URL = ROOT


def parts(url):
    split = urlsplit(url)
    return f"{split.scheme}://{split.netloc}{split.path}", parse_qs(split.query)


def named(query):
    (hint,) = query["for"]
    return signing.loads(hint, salt="minty-email-recipient")["u"]


def button(event, **ctx):
    return notify._COPY[event]({**ctx, notify.FOR_USER: PAYER})["cta_url"]


def test_the_hint_is_the_format_accounts_api_reads():
    assert signing.loads(GOLDEN_HINT, key=GOLDEN_KEY, salt=notify.RECIPIENT_SALT) == {"u": GOLDEN_USER}
    assert notify.RECIPIENT_PARAM == "for"
    assert signing.loads(notify.recipient_hint(PAYER), salt=notify.RECIPIENT_SALT) == {"u": PAYER}
    assert notify.recipient_hint(None) == ""


@pytest.mark.parametrize("event", [notify.RENEWAL_FAILED, notify.DUNNING_RETRY_FAILED,
                                   notify.PAYMENT_RECOVERED])
def test_a_payment_email_opens_the_billing_page_of_its_account(event):
    where, query = parts(button(event, billing_group_id="grp-1", zone=None))
    assert where == ROOT + "/handoff/minty-web"
    assert query["next"] == ["/subscription/billing?account=grp-1"] and named(query) == PAYER
    _where, query = parts(button(event, zone=None))
    assert query["next"] == ["/subscription/billing"]  # no account known: the payer's oldest


def test_trial_ending_opens_the_module_page_for_the_payer():
    eid = str(uuid.uuid4())
    where, query = parts(button(notify.TRIAL_ENDING, entity_id=eid, entity_name="Olive", codes=["PETTY_CASH"]))
    assert where == ROOT + "/handoff/minty-web" and query["entity_id"] == [eid]
    assert query["next"] == [f"/entity/{eid}/company/settings/modules"] and named(query) == PAYER


def test_the_setup_reminder_opens_the_wizard_through_the_module_choice():
    eid = str(uuid.uuid4())
    where, query = parts(button(notify.ONBOARDING_REMINDER, entity_id=eid, entity_name="Olive"))
    assert where == f"{ROOT}/entity/{eid}/modules" and named(query) == PAYER


def test_the_in_app_notice_names_nobody():
    assert "for=" not in notify.handoff_path("/x", entity_id="e")


@pytest.mark.django_db
@pytest.mark.parametrize("kind, path, to", [
    ("requested", "/subscription/subscriptions/incoming", "to"),
    ("accepted", "/subscription/subscriptions", "from"),
    ("declined", "/subscription/subscriptions", "from"),
    ("expired", "/subscription/subscriptions", "from"),
])
def test_a_transfer_email_names_the_person_it_goes_to(monkeypatch, kind, path, to):
    from billing.services import transfers

    offer = SimpleNamespace(id=uuid.uuid4(), entity_id=uuid.uuid4(), from_user_id=uuid.uuid4(),
                            to_user_id=uuid.uuid4(), invitation_id=None, quoted_amount=100,
                            quoted_currency="HKD", accepted_billed_through=None, expires_at=None)
    sent = []
    monkeypatch.setattr(notify, "notify", lambda uid, event, **kw: sent.append((uid, kw["context"])))
    transfers._notify(offer, kind)
    [(uid, context)] = sent
    expected = offer.to_user_id if to == "to" else offer.from_user_id
    where, query = parts(context["portal_url"])
    assert uid == expected and where == ROOT + "/handoff/minty-web"
    assert query["next"] == [path] and named(query) == str(expected)
