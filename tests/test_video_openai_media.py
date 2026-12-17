"""Bounded OpenAI image and speech through the real scheduled Core video path."""

import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import struct
import zlib
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from postbridge.integrations.gitsell import openai_media
from postbridge.models.domain import AgentRunOrm, VideoAgentExecutionOrm, VideoProductionJobOrm
from postbridge.services import video_autopilot
from postbridge.services.video_schedules import enqueue_video_agent_run, synchronize_video_agent_runs
from postbridge.services.video_studio import get_project
from postbridge.workers import video_schedule_tasks, video_tasks
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_generation_profiles import funded, schedule  # noqa: F401
from tests.test_video_image_readback import _install_transport, _past_lease
from tests.test_video_schedules import scheduled  # noqa: F401
from tests.test_video_studio import state  # noqa: F401


PROFILE = {"image": {"provider": "openai", "model": openai_media.IMAGE_MODEL},
           "speech": {"provider": "openai", "model": openai_media.SPEECH_MODEL,
                      "voices_by_language": {"en": "marin", "ru": "cedar"}}}


def _portrait():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1024, 1536, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\x00" + bytes([17, 33, 65]) * 1024) * 1536)) + chunk(b"IEND", b""))


def _example(stage, key, body):
    digest = sha256(json.dumps([True, body], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    raw = _portrait() if stage == "image" else bytes(4800)
    mime = "image/png" if stage == "image" else "audio/pcm"
    encoded = base64.b64encode(raw).decode("ascii")
    receipt = {"contract_version": openai_media.VERSION, "id": digest[:32], "gateway_operation_id": digest[:32],
               "request_key": key, "stage": stage, "request_body_sha256": digest, "provider": "openai",
               "requested_model": body["model"], "resolved_model_or_version": body["model"],
               "provider_request_id": "req_mock_only", "provider_response_id": "resp_mock_only" if stage == "speech" else None,
               "status": "succeeded", "upstream_called": True, "billed_gt": 137, "usage_tokens_charged": 137,
               "finance": {"billed_gt": 137, "provider_usage": {"source": "synthetic_mock", "unit": "tokens",
                           "input": {"text": 12}, "output": {"audio" if stage == "speech" else "image": 17}},
                           "provider_billed_usd": None if stage == "speech" else "0.0025", "provider_cost_usd_estimate": {
                               "amount": "0.0005", "currency": "USD", "tariff_version": "synthetic"}},
               "artifact": {"status": "available", "mime_type": mime, "size_bytes": len(raw),
                            "sha256": sha256(raw).hexdigest(), "expires_at": "2099-12-16T00:00:00Z"}}
    if stage == "image":
        receipt.update(data=[{"b64_json": encoded, "mime_type": mime}], usage={"total_tokens": 137})
    else:
        receipt.update(language=body["language"], voice=body["voice"], audio={**openai_media.AUDIO_FORMAT,
                       "b64_pcm": encoded, "sample_count": 2400, "duration_ms": 100, "transcript": body["text"]})
    return receipt


def _catalogue(enabled=True):
    return {"contract_version": openai_media.VERSION, "region": "ru", "upstream": "openai",
            "profiles": {"image": {"available": enabled, "model": openai_media.IMAGE_MODEL},
                         "speech": {"available": enabled, "model": openai_media.SPEECH_MODEL}}}


@pytest.mark.parametrize(("language", "locale", "voice"), [("ru", "ru-RU", "cedar"), ("en", "en-US", "marin")])
def test_frozen_openai_models_read_both_lost_responses_once(funded, monkeypatch, language, locale, voice):
    db, tenant, *_ = funded
    monkeypatch.setenv("VIDEO_OPENAI_MEDIA_ENABLED", "1")
    calls, records = [], {}
    def gateway(request):
        path = request.url.path
        assert request.url.host == "gitsell.ru"
        if path.endswith("/capabilities"):
            return httpx.Response(200, json=_catalogue())
        stage = "image" if "/images/" in path else "speech"
        calls.append((stage, request.method))
        if request.method == "POST":
            key = request.headers["X-Correlation-Id"]
            assert key not in records
            body = json.loads(request.content)
            if stage == "image":
                assert body == {"prompt": body["prompt"], "model": openai_media.IMAGE_MODEL,
                                "max_units": 990, **openai_media.IMAGE_PROFILE}
            else:
                assert body == {"text": body["text"], "model": openai_media.SPEECH_MODEL, "style": "neutral", "max_units": 853,
                                "language": locale, "voice": voice, "max_output_audio_ms": 15_000}
            with video_tasks.SESSION_LOCAL() as check:
                job_id = key.split(":")[1]
                marker = check.get(VideoProductionJobOrm, job_id).progress_json["steps"][f"{stage}:0"]
                assert marker["state"] == "started" and marker["correlation_id"] == key
            records[key] = _example(stage, key, body)
            with ThreadPoolExecutor(max_workers=1) as other_worker:
                other_worker.submit(video_tasks.process_video_job.run, job_id).result(timeout=10)
            raise httpx.ReadTimeout("synthetic paid response was lost", request=request)
        key = path.rsplit("/", 1)[-1]
        receipt = records[key]
        assert receipt["stage"] == stage
        return httpx.Response(200, headers={"X-Request-ID": receipt["id"]}, json=receipt)

    _install_transport(monkeypatch, gateway)
    def storyboard(path, body, key):
        assert path.endswith("/chat/completions")
        content = {"scenes": [{"duration_seconds": 10, "caption": "Catalogue", "image_prompt": "Seeds in a tray",
                              "narration_text": "Библиотека открыта." if language == "ru" else "The library is open."}],
                   "publication": {"title": "Seed Library", "description": "Open for visitors."}}
        return {"usage": {"total_tokens": 10}, "choices": [{"message": {"content": json.dumps(content)}}]}
    monkeypatch.setattr(video_autopilot, "gateway_json", storyboard)

    task = schedule(funded, PROFILE, language=language)
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id, scheduled=True)
    db.commit()
    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    db.expire_all()
    execution = db.get(VideoAgentExecutionOrm, run.id)
    project = get_project(db, tenant, execution.project_id)
    job_id = project["current"]["job_id"]
    for _ in range(2):
        video_tasks.process_video_job.run(job_id)
        _past_lease(db, job_id)
    video_tasks.process_video_job.run(job_id)
    video_tasks.process_video_job.run(job_id)
    db.expire_all()
    synchronize_video_agent_runs(db)
    db.commit()
    current = get_project(db, tenant, project["id"])["current"]
    assert db.get(AgentRunOrm, run.id).status == "awaiting_review", current
    assert current["generation_profile"] == PROFILE and current["language"] == language
    assert current["scenes"][0]["speech_seconds"] == .1
    assert calls == [("image", "POST"), ("image", "GET"), ("speech", "POST"), ("speech", "GET")]
    usage = current["usage"]
    assert usage["tokens_charged"] == 284 and not usage["uncertain"]
    image, speech = usage["provider_receipts"]
    assert image["finance"]["provider_billed_usd"] == "0.0025"
    assert speech["finance"]["provider_billed_usd"] is None
    assert speech["finance"]["provider_cost_usd_estimate"]["amount"] == "0.0005"
    assert speech["finance"]["provider_usage"]["output"] == {"audio": 17}
    assert speech["voice"] == voice and speech["language"] == locale


def test_unqualified_gateway_stops_before_reservation(funded, monkeypatch):
    db, tenant, *_ = funded
    monkeypatch.setenv("VIDEO_OPENAI_MEDIA_ENABLED", "1")
    def gateway(request):
        assert request.method == "GET" and request.url.path.endswith("/capabilities")
        return httpx.Response(200, json=_catalogue(enabled=False))
    _install_transport(monkeypatch, gateway)
    task = schedule(funded, PROFILE)
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id, scheduled=True)
    db.commit()
    monkeypatch.setattr(video_schedule_tasks, "callback", lambda *_: pytest.fail("reservation reached"))
    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    db.refresh(run)
    assert run.status == "failed" and run.error_code == "VIDEO_GENERATION_PROFILE_UNAVAILABLE"
    assert db.scalar(select(func.count()).select_from(VideoProductionJobOrm)) == 0


@pytest.mark.parametrize(("change", "expected"), [("digest", "invalid_result"), ("voice", "mismatch"),
    ("truncated", "invalid_result"), ("overlong", "invalid_result"), ("finance", "mismatch")])
def test_realtime_receipt_integrity_and_exact_identity(monkeypatch, change, expected):
    key = f"video:{uuid4()}:speech:0"
    body = {"text": "The archive is open.", "style": "neutral", "language": "en-US", "voice": "marin",
            "model": openai_media.SPEECH_MODEL, "max_output_audio_ms": 100, "max_units": 300}
    receipt = _example("speech", key, body)
    expected_identity = {"requested_model": body["model"], "request_body_sha256": openai_media.body_digest(body),
                         "language": body["language"], "voice": body["voice"], "max_output_audio_ms": 100,
                         "transcript_sha256": openai_media.transcript_digest(body["text"])}
    if change == "digest":
        receipt["artifact"]["sha256"] = "0" * 64
    elif change == "voice":
        receipt["voice"] = "cedar"
    elif change == "truncated":
        receipt["audio"]["b64_pcm"] = receipt["audio"]["b64_pcm"][:-4]
    elif change == "overlong":
        expected_identity["max_output_audio_ms"] = 99
    else:
        receipt["finance"]["billed_gt"] = 138
    _install_transport(monkeypatch, lambda request: httpx.Response(200, json=receipt))
    if expected == "mismatch":
        from postbridge.domain.errors import ExternalApiError
        with pytest.raises(ExternalApiError) as error:
            openai_media.read_operation("speech", base="https://gitsell.ru", token="fixture-token", key=key, expected=expected_identity)
        assert error.value.code == "VIDEO_AI_RECONCILIATION_REQUIRED"
    else:
        result = openai_media.read_operation("speech", base="https://gitsell.ru", token="fixture-token", key=key, expected=expected_identity)
        assert result.status == expected and result.finance["billed_gt"] == 137 and result.result is None


def test_readback_refines_unknown_finance_without_double_counting():
    from types import SimpleNamespace
    from postbridge.services import video_openai_media as service
    from postbridge.services.video_studio import job_usage

    step = {"kind": service.KIND, "state": "started", "stage": "speech", "max_units": 300,
            "correlation_id": "video:fixture:speech:0", "identity": {"requested_model": openai_media.SPEECH_MODEL}}
    engine = SimpleNamespace(progress={"steps": {"speech:0": step}}, save=lambda **_: None)
    unknown = {"billed_gt": None, "provider_usage": None, "provider_billed_usd": None}
    service._record(engine, step, openai_media.Receipt("in_progress", "operation-1", {}, unknown, True, None), keep_result=True)
    assert service._pending(step)
    finance = {"billed_gt": 137, "provider_usage": {"source": "fixture", "unit": "tokens", "output": {"audio": 17}},
               "provider_billed_usd": "0.024"}
    expired = openai_media.Receipt("expired", "operation-1", {}, finance, True, None)
    service._record(engine, step, expired, keep_result=False)
    service._record(engine, step, expired, keep_result=False)
    usage = job_usage(SimpleNamespace(progress_json=engine.progress))
    assert usage["tokens_charged"] == 137 and not usage["uncertain"]
    assert usage["provider_receipts"][0]["finance"] == {**finance, "provider_cost_usd_estimate": None}
    assert step["state"] == "expired" and "response" not in step


def test_gateway_binding_change_never_reads_or_resubmits(monkeypatch):
    from types import SimpleNamespace
    from postbridge.services import video_openai_media as service

    original = SimpleNamespace(ai_gateway_base_url="https://gitsell.ru/api/v1", ai_gateway_api_key="original-fixture")
    changed = SimpleNamespace(ai_gateway_base_url=original.ai_gateway_base_url, ai_gateway_api_key="other-fixture")
    step = {"kind": service.KIND, "state": "unknown", "gateway_binding": service._binding(original)}
    engine = SimpleNamespace(progress={"steps": {"image:0": step}}, save=lambda **_: None)
    monkeypatch.setattr(openai_media, "read_operation", lambda *_args, **_kw: pytest.fail("gateway was called"))
    service._exchange(engine, step, changed)
    assert step["state"] == "unknown" and step["gateway_status"] == "gateway_binding_changed"
    assert "units" not in step


def test_changed_input_cannot_consume_a_previous_paid_receipt(monkeypatch):
    from types import SimpleNamespace
    from postbridge.domain.errors import PostbridgeError
    from postbridge.services import video_openai_media as service

    payload = {"model": openai_media.SPEECH_MODEL, "text": "Original"}
    step = {"kind": service.KIND, "state": "unknown", "stage": "speech", "max_units": 300,
            "artifact_id": "fixture", "identity": {"request_body_sha256": openai_media.body_digest({**payload, "max_units": 300})}}
    engine = SimpleNamespace(progress={"steps": {"speech:0": step}})
    monkeypatch.setattr(openai_media, "read_operation", lambda *_args, **_kw: pytest.fail("gateway was called"))
    with pytest.raises(PostbridgeError) as error:
        service.paid_media_step(engine, name="speech:0", stage="speech", payload={**payload, "text": "Changed"},
                                artifact_id="fixture", consume=lambda _body: None, restore=lambda: None)
    assert error.value.code == "VIDEO_AI_RECONCILIATION_REQUIRED"
