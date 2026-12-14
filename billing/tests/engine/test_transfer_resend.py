# ruff: noqa: F811 - db_session is the imported fixture, named by each test
"""Resend request on Transfer Subscription's pending panel (07-C, the owner 2026-12-14).

The payer who asked may send the same request email again, as often as they like (no limit -
the owner's answer). Nothing on the offer changes: its deadline (`expires_at`) stays, and so does
the day it was sent. Only the person who asked may resend, and only while it is still pending.
"""
from __future__ import annotations

from datetime import timedelta

from billing.tests.engine.test_subscription_transfer import (  # noqa: F401 - db_session is a fixture
    ENTITY,
    NEW,
    NOW,
    OLD,
    _offer,
    _wire,
    db_session,
)
from billing.tests.engine.test_transfer_invite import INVITEE, invite  # noqa: F401 - a fixture


def _mail(monkeypatch):
    from billing.services import notify

    sent: list = []
    monkeypatch.setattr(
        notify, "notify",
        lambda uid, event, *, dedupe_key, context=None: sent.append(
            {"uid": uid, "event": event, "key": dedupe_key, "context": context or {}}
        ) or True,
    )
    return sent


def test_the_payer_who_asked_can_resend_and_the_deadline_stays(db_session, monkeypatch):
    from billing.services import notify

    transfers, calls = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers)
    expires, created = offer.expires_at, offer.created_at
    sent = _mail(monkeypatch)

    ok, msg = transfers.resend_transfer(OLD, offer.id)
    offer.refresh_from_db()

    assert ok is True and msg
    assert offer.status == "pending"
    assert offer.expires_at == expires, "the original deadline stays"
    assert offer.created_at == created
    [mail] = sent
    assert mail["event"] == notify.SUBSCRIBER_TRANSFER_REQUESTED
    assert str(mail["uid"]) == str(NEW)
    assert mail["context"]["expires_at"] == expires
    assert mail["key"] != f"transfer-{offer.id}-requested", "a fresh key, or it would be deduped"
    assert [a["action"] for a in calls["audit"]] == ["transfer_resent"]


def test_every_press_sends_again(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers)
    sent = _mail(monkeypatch)

    assert transfers.resend_transfer(OLD, offer.id)[0] is True
    assert transfers.resend_transfer(OLD, offer.id)[0] is True

    assert len(sent) == 2
    assert sent[0]["key"] != sent[1]["key"]


def test_only_the_payer_who_asked_may_resend(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers)
    sent = _mail(monkeypatch)

    ok, msg = transfers.resend_transfer(NEW, offer.id)

    assert ok is False and "Only the person who started this handover" in msg
    assert sent == []


def test_a_closed_offer_is_not_resent(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers, status="cancelled")
    sent = _mail(monkeypatch)

    ok, msg = transfers.resend_transfer(OLD, offer.id)

    assert ok is False and "isn't open any more" in msg
    assert sent == []


def test_an_offer_being_charged_is_not_resent(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers, status="charging", attempt=1)
    sent = _mail(monkeypatch)

    ok, msg = transfers.resend_transfer(OLD, offer.id)

    assert ok is False and "already being processed" in msg
    assert sent == []


def test_an_unknown_offer_is_not_resent(db_session, monkeypatch):
    import uuid

    transfers, _ = _wire(monkeypatch, db_session)
    sent = _mail(monkeypatch)

    ok, msg = transfers.resend_transfer(OLD, uuid.uuid4())

    assert ok is False and "isn't open any more" in msg
    assert sent == []


def test_an_invited_recipient_gets_it_again_at_the_invited_address(
    db_session, monkeypatch, invite
):
    from billing.services import notify

    transfers, _ = _wire(monkeypatch, db_session)
    monkeypatch.setattr(notify, "base_url", lambda: "https://accounts.example")
    _ok, _msg, made = invite(INVITEE)
    sent = _mail(monkeypatch)

    ok, _msg = transfers.resend_transfer(OLD, made["id"])

    assert ok is True
    [mail] = sent
    assert str(mail["uid"]) == str(OLD)
    assert mail["context"]["to_email"] == INVITEE
    assert mail["context"]["portal_url"] == "https://accounts.example/invitation/accept/tok-1"


def test_the_recipients_address_is_named(db_session, monkeypatch, invite):
    transfers, _ = _wire(monkeypatch, db_session)
    offer = _offer(db_session, transfers)
    assert transfers.recipient_email(offer) == "new@test.com"


def test_an_invitees_address_is_named(db_session, monkeypatch, invite):
    from minty_db.models import SubscriptionTransfer

    transfers, _ = _wire(monkeypatch, db_session)
    _ok, _msg, made = invite(INVITEE)
    assert transfers.recipient_email(SubscriptionTransfer.objects.get(id=made["id"])) == INVITEE


def test_the_pending_panel_reads_the_recipients_address(db_session, monkeypatch):
    """``pending_transfer.to_email``: the panel says "sent to <name> (<email>)"."""
    from billing.services import portal, store

    transfers, _ = _wire(monkeypatch, db_session)
    _offer(db_session, transfers, expires=NOW + timedelta(days=7))
    monkeypatch.setattr(store, "subscriber_for_entity", lambda _e: OLD)

    payload = portal.build_subscriber_options(OLD, ENTITY)

    assert payload is not None
    assert payload["pending_transfer"]["to_email"] == "new@test.com"
