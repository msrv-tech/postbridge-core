"""Slot-bound photo intake through the real Core HTTP and scheduler entry points."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ValidationError
from postbridge.models.domain import AgentTaskOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import managed_output_policy as policy
from postbridge.services import managed_photo_ingress as ingress
from postbridge.services import managed_producer_hosted as producer_hosted
from postbridge.services import managed_recurring_input as recurring
from postbridge.services import material_selections, ready_release_refill
from postbridge.services.prepared_editorial_stock import occurrence
from postbridge.services.video_publication import fingerprint
from postbridge.workers import ready_release_tasks
from tests.test_managed_editorial_output import _due, _headers, hosted  # noqa: F401
from tests.test_managed_recurring_input import _verified_photo, configured  # noqa: F401
from tests.test_ready_release_buffer import ready_database  # noqa: F401


@pytest.fixture
def slot_clock(monkeypatch):
    class Clock(datetime):
        instant = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    for module in (ingress, policy, producer_hosted, recurring, ready_release_refill, ready_release_tasks):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


def _entry_url(task, claim_id):
    return f"/internal/service/agent/tasks/{task}/ready-buffer/producer-inputs/{claim_id}"


class ProtectedPeer:
    PATH = "/producer-photo-ingresses"

    def __init__(self, client, tenant, task, clock, disclosure):
        self.client, self.tenant, self.task, self.clock = client, tenant, task, clock
        self.headers = _headers(tenant)
        self.disclosure = disclosure
        self.offer_count = 0
        self.byte_reads = 0
        self.ensure_count = 0
        self.read_count = 0
        self.prior_entry = None
        self.ack = self.receipt = self.photo = None
        self.withhold_ack = False
        self.offer_requests = []
        self.preparations = []

    def post(self, path, payload, *, timeout):
        if path == self.PATH:
            offer = ingress.OfferRequest.model_validate(payload)
            body = offer.model_dump(mode="json", include=set(ingress.EntryRequest.model_fields))
            url = _entry_url(self.task, offer.claim_id)
            if offer.op == "offer":
                self.offer_count += 1
                self.offer_requests.append((url, body))
                assert self.client.post(url + "/context", headers=self.headers,
                    json={"claim_sha256": offer.claim_sha256}).status_code == 409
                response = self.client.post(url + "/photo-ingress/read", headers=self.headers, json=body)
                assert response.status_code == 200, response.text
                assert response.headers["cache-control"] == "no-store"
                received = response.json()
                entry = ingress.PhotoIngressEntry.model_validate(received["entry"])
                assert offer.entry_sha256 == fingerprint(ingress.document(entry))
                assert entry.entry_id != self.prior_entry
                self.prior_entry = entry.entry_id
                assert "asset_ref" not in response.json()["entry"]["evidence"]
                reply = self.client.post(url + "/photo-ingress/jpeg", headers=self.headers, json=body)
                assert reply.status_code == 200, reply.text
                self.byte_reads += 1
                assert reply.headers["content-type"] == "image/jpeg" and reply.headers["cache-control"] == "no-store"
                assert reply.headers["X-Material-SHA256"] == sha256(reply.content).hexdigest() == entry.file_sha256
                assert len(reply.content) == entry.byte_size
                self.photo = entry
                copy = policy.wire.OutputCopy(title=f"Reviewed {entry.evidence.title}",
                    caption=self.disclosure + "\n" + entry.evidence.credit, language="en")
                self.ack = ingress.PhotoIngressAck(entry_id=entry.entry_id, entry_sha256=offer.entry_sha256,
                    supplier_scope_sha256=entry.supplier_scope_sha256, scheduled_for=entry.scheduled_for, item_id=uuid4(),
                    selection_sha256=entry.selection_sha256, file_sha256=entry.file_sha256,
                    copy_sha256=fingerprint(ingress.document(copy)), rights_proof_sha256="7" * 64, committed_at=self.clock.instant)
                self.copy = copy
                return None  # Remote storage committed and the offer reply was lost.
            if self.withhold_ack:
                return {"state": "pending"}
            assert self.ack.entry_id == offer.entry_id
            return {"state": "acknowledged", "ack": ingress.document(self.ack)}
        if path == "/producer-inputs":
            response = self.client.post(_entry_url(self.task, payload["claim_id"]) + "/context", headers=self.headers,
                                        json={"claim_sha256": payload["claim_sha256"]})
            assert response.status_code == 200, response.text
            document = response.json()
            assert document["photo_ingress_ack"] == ingress.document(self.ack)
            claim = recurring.RecurringClaim.model_validate(document["claim"])
            if payload["op"] == "ensure":
                self.ensure_count += 1
                self.receipt = recurring.RecurringReceipt(claim_id=claim.claim_id, claim_sha256=payload["claim_sha256"],
                    receipt_id=uuid4(), verification_receipt_sha256="8" * 64, valid_until=claim.scheduled_for + timedelta(minutes=2),
                    item=recurring.PhotoInput(format="native_photo", item_id=self.ack.item_id, copy=self.copy, selection=claim.selection),
                    photo_ingress_ack_sha256=fingerprint(ingress.document(self.ack)))
                return None  # R5 lost ACK is recovered separately.
            self.read_count += 1
            return {"state": "verified", "receipt": recurring._json(self.receipt)}
        assert path == "/producer-preparations"
        self.preparations.append(payload)
        return None  # The paired Hosted/Standalone proof boundary is outside this Core fixture.


@pytest.mark.parametrize(("completion_order", "pin", "disclosure"), [
    ((1, 2), "a" * 64, "Reviewed photo series"),
    ((2, 1), "d" * 64, "Archive photographs"),
])
def test_scheduler_holds_until_exact_ingress_readback(configured, monkeypatch, slot_clock, completion_order, pin, disclosure):
    tenant, task, due, archive, source, _ = configured(1, photo_ingress_scope=pin, disclosure=disclosure)
    with TestClient(app) as client:
        peer = ProtectedPeer(client, tenant, task, slot_clock, disclosure)
        monkeypatch.setattr(producer_hosted, "_post", peer.post)
        for index in range(3):
            start = due - timedelta(minutes=1)
            slot_clock.instant = start
            with SESSION_LOCAL() as db:
                if index == 0:
                    _verified_photo(db, db.get(AgentTaskOrm, archive), source, completion_order[0], start - timedelta(seconds=5))
                newest = completion_order[1] if index == 0 else index + 2
                asset, checksum = _verified_photo(db, db.get(AgentTaskOrm, archive), source, newest, start)
                db.commit()

            peer.withhold_ack = True
            ready_release_tasks.refill_ready_buffer.run(task, tenant)
            assert peer.offer_count == peer.byte_reads == index + 1 and peer.ensure_count == index
            assert peer.photo.file_sha256 == checksum
            assert peer.photo.supplier_scope_sha256 == pin
            assert peer.photo.scheduled_for == due and peer.photo.evidence.title == f"Catalogue entry {newest}"
            url, cursor = peer.offer_requests[-1]
            assert client.post(url + "/photo-ingress/read", json=cursor).status_code == 403
            assert client.post(url + "/photo-ingress/read", headers=_headers(str(uuid4())), json=cursor).status_code == 404
            wrong = {**cursor, "entry_sha256": "0" * 64}
            assert client.post(url + "/photo-ingress/read", headers=peer.headers, json=wrong).status_code == 409
            peer.withhold_ack = False
            ready_release_tasks.refill_ready_buffer.run(task, tenant)
            ready_release_tasks.refill_ready_buffer.run(task, tenant)
            assert peer.offer_count == peer.byte_reads == peer.ensure_count == index + 1
            assert peer.read_count == len(peer.preparations) == index + 1
            with SESSION_LOCAL() as db:
                _, release_id = occurrence(db, tenant, task, due.isoformat())
                release = db.get(ReadyReleaseOrm, release_id)
                state = release.issue[recurring.STATE]
                claim = recurring.RecurringClaim.model_validate(state["claim"])
                context = policy._bound_context(release)
                assert context.recurring_input.photo_ingress_ack_sha256 == fingerprint(ingress.document(peer.ack))
                assert context.output_copy == peer.copy
                frame, = context.material_selection.frames
                assert str(frame.asset_id) == asset and frame.sha256 == checksum
                changed = peer.ack.model_copy(update={"item_id": uuid4()})
                with pytest.raises(ValidationError):
                    ingress.start_source(db, claim, changed, now=start)
                db.rollback()
                assert db.scalar(select(PublicationTargetOrm.id)) is None
            slot_clock.instant = due
            expired = client.post(url + "/photo-ingress/read", headers=peer.headers, json=cursor)
            assert expired.status_code == 409 and expired.json()["code"] == "READY_BUFFER_DEADLINE_MISSED"
            assert not (_due(tenant, task, due, monkeypatch) or {}).get("publication_target_id")
            due += timedelta(minutes=5)


def test_missing_bytes_revoked_actor_and_mismatched_ack_hold_the_slot(configured, monkeypatch, slot_clock):
    tenant, task, due, archive, source, _ = configured(1, photo_ingress_scope="d" * 64)
    slot_clock.instant = start = due - timedelta(minutes=1)
    with SESSION_LOCAL() as db:
        _verified_photo(db, db.get(AgentTaskOrm, archive), source, 1, start)
        db.commit()
        ready_release_refill.run_cycle(db, task, tenant, now=start)
        db.commit()
        claim, _ = recurring.claim_preparation(db, tenant, task, now=start)
        db.commit()
    def reserve():
        with SESSION_LOCAL() as db:
            offer = ingress.start_offer(db, claim, now=start)
            db.commit()
            return offer

    with ThreadPoolExecutor(max_workers=2) as workers:
        offers = list(workers.map(lambda _: reserve(), range(2)))
    assert sorted(offer.op for offer in offers) == ["offer", "read"]
    assert offers[0].entry_sha256 == offers[1].entry_sha256
    offer = offers[0]
    cursor = offer.model_dump(mode="json", include=set(ingress.EntryRequest.model_fields))
    url, headers = _entry_url(task, claim.claim_id), _headers(tenant)
    with TestClient(app) as client:
        with monkeypatch.context() as fault:
            fault.setattr(ingress, "read_media_object", lambda *args, **kwargs: b"bad")
            reply = client.post(url + "/photo-ingress/jpeg", headers=headers, json=cursor)
            assert reply.status_code == 409 and reply.json()["code"] == "READY_BUFFER_MATERIALS_CHANGED"

        def deny(_):
            raise material_selections.material_error("MATERIAL_ACTOR_REVOKED", "Test authorization revoked")

        with monkeypatch.context() as fault:
            fault.setattr(material_selections, "_assert_actor", deny)
            assert client.post(url + "/photo-ingress/read", headers=headers, json=cursor).status_code == 403
            assert client.post(url + "/photo-ingress/jpeg", headers=headers, json=cursor).status_code == 403
        ok = client.post(url + "/photo-ingress/read", headers=headers, json=cursor)
        assert ok.status_code == 200, ok.text
    entry = ingress.PhotoIngressEntry.model_validate(ok.json()["entry"])
    bad = ingress.PhotoIngressAck(entry_id=entry.entry_id, entry_sha256=offer.entry_sha256,
        supplier_scope_sha256=entry.supplier_scope_sha256, scheduled_for=entry.scheduled_for, selection_sha256=entry.selection_sha256,
        file_sha256="0" * 64, item_id=uuid4(), copy_sha256="1" * 64, rights_proof_sha256="2" * 64, committed_at=start)
    with SESSION_LOCAL() as db:
        with pytest.raises(ValidationError) as changed:
            ingress.start_source(db, claim, bad, now=start)
        assert changed.value.code == "READY_BUFFER_MATERIALS_CHANGED"
        db.rollback()
        release = db.get(ReadyReleaseOrm, str(claim.release_id))
        assert not release.issue[recurring.STATE][ingress.KEY].get("ack")
        assert db.scalar(select(PublicationTargetOrm.id)) is None

        ack = bad.model_copy(update={"file_sha256": entry.file_sha256})
        assert ingress.start_source(db, claim, ack, now=start)
        db.commit()
        receipt = recurring.RecurringReceipt(claim_id=claim.claim_id, claim_sha256=offer.claim_sha256,
            receipt_id=uuid4(), verification_receipt_sha256="8" * 64, valid_until=due + timedelta(minutes=2),
            item=recurring.PhotoInput(format="native_photo", item_id=ack.item_id, selection=claim.selection,
                copy={"title": "Original", "caption": "Fixture series\nAltered copy", "language": "en"}),
            photo_ingress_ack_sha256=fingerprint(ingress.document(ack)))
        with pytest.raises(ValidationError) as copy_changed:
            recurring.accept_verified_receipt(db, tenant, task, receipt, now=start)
        assert copy_changed.value.code == "READY_BUFFER_MATERIALS_CHANGED"
        db.rollback()


def test_lost_offer_without_durable_remote_ack_never_starts_source(configured, monkeypatch, slot_clock):
    tenant, task, due, archive, source, _ = configured(1, photo_ingress_scope="e" * 64)
    slot_clock.instant = due - timedelta(minutes=1)
    with SESSION_LOCAL() as db:
        _verified_photo(db, db.get(AgentTaskOrm, archive), source, 1, slot_clock.instant)
        db.commit()
    calls = []

    def no_ack(path, payload, *, timeout):
        assert path == ProtectedPeer.PATH
        calls.append((payload["entry_id"], payload["op"]))
        return None if payload["op"] == "offer" else {"state": "unknown"}

    monkeypatch.setattr(producer_hosted, "_post", no_ack)
    for advance in (0, 3, 5):
        slot_clock.instant += timedelta(seconds=advance)
        ready_release_tasks.refill_ready_buffer.run(task, tenant)
    assert len({entry for entry, _ in calls}) == 1
    assert [op for _, op in calls] == ["offer", "read", "read", "read"]
    slot_clock.instant = due
    assert not (_due(tenant, task, due, monkeypatch) or {}).get("publication_target_id")
