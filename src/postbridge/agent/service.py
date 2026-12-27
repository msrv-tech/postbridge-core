from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from postbridge.agent.editorial import build_post_editor, build_topic_researcher, receipt_usage
from postbridge.agent.sdk_runtime import ProviderReceipt
from postbridge.agent.policies import evaluate_policy_guardrails
from postbridge.agent.providers.openai_compatible import ensure_openai_compatible_provider
from postbridge.agent.storage import (
    append_run_step,
    create_agent_run,
    create_review_queue_item,
    materialize_candidate_on_approval,
    resolve_review_item,
    resolve_agent_policy,
    resolve_agent_workspace_policy,
    mark_run_completed,
    mark_run_failed,
    mark_run_started,
    save_candidate,
    summarize_tool_trace,
)
from postbridge.config import get_settings
from postbridge.agent.tools import (
    build_review_payload,
    canonical_angle_family,
    extract_candidate_angle,
    find_default_provider,
    find_similar_embeddings,
    fingerprint_text,
    historical_angle_pressure,
    upsert_content_embedding,
)
from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import AgentTaskOrm
from postbridge.observability.logging import (
    log_agent_run_completed,
    log_agent_run_failed,
    log_agent_run_started,
    log_agent_step_completed,
    log_review_item_created,
)
from postbridge.observability.metrics import (
    inc_agent_review_item_created,
    inc_agent_run_completed,
    inc_agent_run_failed,
    inc_agent_run_started,
    observe_agent_run_duration_seconds,
    observe_agent_step_duration_seconds,
    observe_agent_token_usage,
    observe_agent_tool_calls,
)
from postbridge.services.ai_editor_chat import (
    append_agent_editor_candidate_ready,
    append_agent_editor_context_loaded,
    append_agent_editor_run_completed,
    append_agent_editor_run_started,
    append_agent_editor_source_package_ready,
    append_ai_chat_error,
)

SEARCH_IMAGE_MODES = {"none", "web_search", "generate"}


def _normalize_search_image_mode(value: Any, *, fallback_image_request: bool) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"off", "false", "no", "without_images", "no_images"}:
        return "none"
    if normalized in {"search", "web", "network", "source", "source_images"}:
        return "web_search"
    if normalized in {"generation", "generated"}:
        return "generate"
    if normalized in SEARCH_IMAGE_MODES:
        return normalized
    return "web_search" if fallback_image_request else "none"


class EditorialExecutionService:
    def __init__(self, session: Session) -> None:
        self._session = session

    def run_once(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        mode: str,
        user_request: str | None,
        topic_definition: str | None,
        editorial_instructions: str | None = None,
        content_item_id: str | None,
        max_candidates: int,
        agent_task: AgentTaskOrm | None = None,
        autonomy_mode: str | None = None,
        image_request: bool = False,
        search_image_mode: str | None = None,
        seed_urls: list[str] | None = None,
        approved_image_urls: list[str] | None = None,
        require_source_approval: bool = False,
        editorial_photo_policy=None,
        editorial_photo_slot=None,
        editorial_photo_publish: bool = False,
        editorial_preparation=None,
        research_occurrence_id: str | None = None,
        claimed_editorial_run_id: str | None = None,
    ) -> dict[str, Any]:
        record_editor_timeline = bool(mode == "post_copilot" and content_item_id)
        timeline_content_item_id = content_item_id
        policy, policy_resolution = resolve_agent_policy(
            self._session,
            tenant_id=tenant_id,
            channel_id=channel_id,
            mode=autonomy_mode or (agent_task.autonomy_mode if agent_task else None),
        )
        _, workspace_policy_resolution = resolve_agent_workspace_policy(
            self._session,
            tenant_id=tenant_id,
            channel_id=channel_id,
        )
        workspace_policy = workspace_policy_resolution.get("effective_workspace_policy") or {}
        normalized_search_image_mode = _normalize_search_image_mode(
            search_image_mode,
            fallback_image_request=image_request,
        )
        if editorial_photo_policy:
            from postbridge.services.editorial_photo import PHOTO_TOPIC_CANDIDATES

            normalized_search_image_mode = "none"
            image_request = False
            max_candidates = PHOTO_TOPIC_CANDIDATES
        effective_image_request = (
            normalized_search_image_mode in {"web_search", "generate"}
            if mode == "topic_scout" and search_image_mode is not None
            else image_request
        )
        provider_row = find_default_provider(self._session, tenant_id=tenant_id)
        provider = ensure_openai_compatible_provider(provider_row)
        model = agent_task.model_name if agent_task and agent_task.model_name else provider.model_name
        resolved_sources = None
        if research_occurrence_id is not None:
            from postbridge.agent.research import Discovery

            def current_research_policy():
                _, resolution = resolve_agent_workspace_policy(self._session, tenant_id=tenant_id, channel_id=channel_id)
                return resolution.get("effective_workspace_policy") or {}

            discovery = Discovery(self._session, research_occurrence_id, tenant_id, agent_task.id, channel_id)
            discovered = discovery.prepare(workspace_policy, current_policy=current_research_policy)
            if discovered is None:
                return {"agent_run_id": research_occurrence_id} if discovery.failure_recorded else {}
            run, resolved_sources = discovered
            run.model, run.provider_type = model, provider.provider_type
        elif claimed_editorial_run_id:
            from postbridge.agent.storage import get_agent_run

            run = get_agent_run(self._session, tenant_id=tenant_id, run_id=claimed_editorial_run_id)
            if (not editorial_photo_policy or agent_task is None or run.agent_task_id != agent_task.id
                    or run.channel_id != channel_id or run.status != "queued"):
                return {}
            run.model, run.provider_type = model, provider.provider_type
        else:
            run = create_agent_run(
                self._session,
                tenant_id=tenant_id,
                channel_id=channel_id,
                graph_name=mode,
                trigger_type="scheduled" if agent_task is not None else "api",
                user_request=user_request,
                topic_definition=topic_definition,
                agent_task_id=agent_task.id if agent_task else None,
                content_item_id=content_item_id,
                model=model,
                provider_type=provider.provider_type,
            )
        mark_run_started(self._session, run)
        if record_editor_timeline:
            append_agent_editor_run_started(
                self._session,
                tenant_id=tenant_id,
                content_item_id=content_item_id,
                agent_run_id=run.id,
                user_request=user_request,
            )
        run_started_at = datetime.now(UTC)
        provider_steps = {}
        provider_trace = []

        def record_provider_start(call_id: str) -> None:
            # Publish the running record and pending call before dispatch. A
            # lost response must remain distinguishable from a free request.
            provider_steps[call_id] = append_run_step(self._session,
                agent_run_id=run.id, tenant_id=tenant_id, step_name="sdk_provider_call",
                status="pending", output_payload={"call_id": call_id, "status": "pending"})
            self._session.commit()

        def record_provider_receipt(receipt: ProviderReceipt) -> None:
            provider_trace.append({"tool": "sdk.provider_call", "usage": receipt_usage(receipt),
                "receipt": receipt.model_dump(), "usage_format": get_settings().agent_llm_usage_format})
            step = provider_steps.get(receipt.call_id)
            if step is None:
                step = append_run_step(self._session, agent_run_id=run.id, tenant_id=tenant_id,
                    step_name="sdk_provider_call", status="pending")
            step.status = "error" if receipt.status == "failed" else "ok" if receipt.status == "succeeded" else "warning"
            step.output_json = json.dumps(receipt.model_dump(), ensure_ascii=True)
            step.completed_at = datetime.now(UTC)
            summary = summarize_tool_trace(provider_trace)
            run.token_usage_json = json.dumps(summary["usage_totals"], ensure_ascii=True)
            run.trace_json = json.dumps({"runtime": "openai_agents_sdk", "trace": provider_trace,
                "tool_summary": summary}, ensure_ascii=True)
            self._session.commit()
        log_agent_run_started(run.id, tenant_id=tenant_id, channel_id=channel_id, mode=mode)
        inc_agent_run_started(mode)
        append_run_step(
            self._session,
            agent_run_id=run.id,
            tenant_id=tenant_id,
            step_name="run_started",
            status="ok",
            input_payload={
                "mode": mode,
                "user_request": user_request,
                "topic_definition": topic_definition,
                "content_item_id": content_item_id,
                "autonomy_mode": policy.mode,
                "search_image_mode": normalized_search_image_mode,
                "require_source_approval": require_source_approval,
                "policy_resolution": policy_resolution,
                "workspace_policy_resolution": workspace_policy_resolution,
            },
            started_at=run_started_at,
            completed_at=run_started_at,
        )
        preparation_id = editorial_preparation.id if editorial_preparation is not None else None
        if preparation_id:
            from postbridge.services.prepared_editorial_stock import record_run

            record_run(self._session, editorial_preparation, run.id,
                       policy=policy_resolution, workspace_policy=workspace_policy_resolution)
        materialization_scope = None
        try:
            sdk_started_at = datetime.now(UTC)
            if mode == "post_copilot":
                adapter = build_post_editor(session=self._session, provider=provider)
            else:
                adapter = build_topic_researcher(
                    session=self._session,
                    provider=provider,
                    max_candidates=max_candidates,
                )
            state = adapter.invoke(
                {
                    "tenant_id": tenant_id,
                    "channel_id": channel_id,
                    "mode": mode,
                    "user_request": user_request,
                    "topic_definition": topic_definition,
                    "editorial_instructions": editorial_instructions,
                    "image_request": effective_image_request,
                    "search_image_mode": normalized_search_image_mode,
                    "search_image_mode_source": "task" if search_image_mode is not None else "legacy_image_request",
                    "editorial_photo": bool(editorial_photo_policy),
                    "content_item_id": content_item_id,
                    "agent_task_id": agent_task.id if agent_task else None,
                    "agent_run_id": run.id,
                    "seed_urls": seed_urls or [],
                    "approved_image_urls": approved_image_urls or [],
                    "require_source_approval": require_source_approval,
                    "workspace_policy": workspace_policy,
                    **({"resolved_research_sources": resolved_sources} if resolved_sources is not None else {}),
                    "tool_trace": [],
                    "errors": [],
                },
                on_provider_start=record_provider_start,
                on_provider_receipt=record_provider_receipt,
            )
            sdk_completed_at = datetime.now(UTC)
            hosted_photo_choice = None
            if editorial_photo_slot is not None and state.get("selected_candidates"):
                from postbridge.services.editorial_photo import choose_photo_topic

                hosted_photo_choice = choose_photo_topic(
                    self._session, tenant_id, channel_id, state["selected_candidates"], provider,
                    scheduled_slot=editorial_photo_slot, run_id=run.id)
            materialization_scope = self._session.begin_nested()
            if record_editor_timeline:
                append_agent_editor_context_loaded(
                    self._session,
                    tenant_id=tenant_id,
                    content_item_id=content_item_id,
                    agent_run_id=run.id,
                )
            append_run_step(
                self._session,
                agent_run_id=run.id,
                tenant_id=tenant_id,
                step_name="sdk_invoke",
                status="ok",
                output_payload={"selected_candidates": len(state.get("selected_candidates") or [])},
                started_at=sdk_started_at,
                completed_at=sdk_completed_at,
            )
            log_agent_step_completed(
                run.id,
                tenant_id=tenant_id,
                step_name="sdk_invoke",
                status="ok",
                duration_ms=int((sdk_completed_at - sdk_started_at).total_seconds() * 1000),
            )
            observe_agent_step_duration_seconds(
                "sdk_invoke",
                max((sdk_completed_at - sdk_started_at).total_seconds(), 0.0),
            )
            review_items: list[dict[str, Any]] = []
            source_package_review_items: list[dict[str, Any]] = []
            saved_candidates: list[dict[str, Any]] = []
            auto_materialized: list[dict[str, Any]] = []
            guardrail_blocks: list[dict[str, Any]] = []
            source_package = state.get("source_package") if isinstance(state.get("source_package"), dict) else {}
            source_package_summary = (
                state.get("source_package_summary") if isinstance(state.get("source_package_summary"), dict) else {}
            )
            source_package_sources = (
                source_package.get("primary_sources_details")
                if isinstance(source_package.get("primary_sources_details"), list)
                else []
            )
            explicit_seed_urls = [item for item in (seed_urls or []) if isinstance(item, str) and item.strip()]
            if (
                mode == "post_copilot"
                and require_source_approval
                and not explicit_seed_urls
                and bool(source_package_sources)
                and isinstance(user_request, str)
                and user_request.strip()
            ):
                candidate_started_at = datetime.now(UTC)
                preview_candidate = {
                    "topic": "Source package approval",
                    "headline": user_request.strip()[:512],
                    "body_markdown": "",
                    "summary": f"Selected sources: {len(source_package_sources)}",
                    "why_now": "Awaiting source approval before draft generation",
                    "style_fit_summary": "Source package preview",
                    "source_bundle": source_package,
                    "scores": {
                        "source_corroboration": source_package_summary.get("corroboration_score") or 0.0,
                        "source_freshness": source_package_summary.get("freshness_score") or 0.0,
                        "source_quality": source_package_summary.get("corroboration_score") or 0.0,
                    },
                    "risk_flags": source_package_summary.get("risk_flags") or [],
                    "draft_json": {
                        "source_package": source_package,
                        "source_package_summary": source_package_summary,
                    },
                }
                row = save_candidate(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    channel_id=channel_id,
                    content_item_id=content_item_id,
                    candidate=preview_candidate,
                )
                append_run_step(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    step_name="candidate_saved",
                    status="ok",
                    output_payload={
                        "candidate_id": row.id,
                        "headline": row.headline,
                        "topic": row.topic,
                    },
                    started_at=candidate_started_at,
                    completed_at=datetime.now(UTC),
                )
                approved_seed_urls = [
                    item.get("url")
                    for item in source_package_sources
                    if isinstance(item, dict) and isinstance(item.get("url"), str) and item.get("url")
                ]
                review_payload = {
                    "kind": "source_package",
                    "candidate_id": row.id,
                    "channel_id": channel_id,
                    "content_item_id": content_item_id,
                    "autonomy_mode": policy.mode,
                    "user_request": user_request,
                    "topic_definition": topic_definition,
                    "image_request": effective_image_request,
                    "search_image_mode": normalized_search_image_mode,
                    "source_package": source_package,
                    "source_package_summary": source_package_summary,
                    "approved_seed_urls": approved_seed_urls,
                    "review_hints": ["confirm_sources"],
                    "workflow_preset": "source_package_approval",
                    "suggested_decision": "approved",
                    "suggested_review_action": "approve_as_is",
                    "proposed_next_action": "review_source_package",
                    "created_at": row.created_at.isoformat(),
                }
                review_row = create_review_queue_item(
                    self._session,
                    tenant_id=tenant_id,
                    channel_id=channel_id,
                    agent_run_id=run.id,
                    candidate_id=row.id,
                    review_payload=review_payload,
                )
                source_package_review_items.append(
                    {
                        "review_item_id": review_row.id,
                        "candidate_id": row.id,
                        "status": review_row.status,
                        "kind": "source_package",
                    }
                )
                append_run_step(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    step_name="source_package_review_item_created",
                    status="ok",
                    output_payload={
                        "review_item_id": review_row.id,
                        "candidate_id": row.id,
                        "source_count": len(source_package_sources),
                        "image_candidate_count": len(source_package.get("image_candidates") or []),
                    },
                )
                log_review_item_created(
                    review_row.id,
                    candidate_id=row.id,
                    tenant_id=tenant_id,
                    channel_id=channel_id,
                )
                inc_agent_review_item_created()
                if record_editor_timeline:
                    append_agent_editor_source_package_ready(
                        self._session,
                        tenant_id=tenant_id,
                        content_item_id=content_item_id,
                        agent_run_id=run.id,
                        source_count=len(source_package_sources),
                        image_candidate_count=len(source_package.get("image_candidates") or []),
                    )
                result = {
                    "agent_run_id": run.id,
                    "mode": mode,
                    "status": "awaiting_review",
                    "autonomy_mode": policy.mode,
                    "policy_resolution": policy_resolution,
                    "candidates": [],
                    "review_items": [],
                    "source_package_review_items": source_package_review_items,
                    "auto_materialized": [],
                    "guardrail_blocks": [],
                    "tool_trace": state.get("tool_trace") or [],
                    "runtime": "openai_agents_sdk",
                    "usage_pending": False,
                }
                append_run_step(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    step_name="run_completed",
                    status="ok",
                    output_payload={
                        "candidate_count": 0,
                        "review_count": 0,
                        "source_package_review_count": len(source_package_review_items),
                        "auto_materialized_count": 0,
                    },
                )
                tool_summary = summarize_tool_trace(state.get("tool_trace") or [])
                duration_seconds = max((datetime.now(UTC) - run_started_at).total_seconds(), 0.0)
                mark_run_completed(
                    self._session,
                    run,
                    trace=state.get("tool_trace") or [],
                    result=result,
                    review_created=True,
                    token_usage=tool_summary["usage_totals"],
                    schedule_claimed=bool(editorial_photo_policy or research_occurrence_id),
                    update_schedule=not preparation_id and run.trigger_type != "manual",
                )
                if mode == "post_copilot" and timeline_content_item_id:
                    append_agent_editor_run_completed(
                        self._session,
                        tenant_id=tenant_id,
                        content_item_id=timeline_content_item_id,
                        agent_run_id=run.id,
                        result=result,
                    )
                log_agent_run_completed(
                    run.id,
                    tenant_id=tenant_id,
                    channel_id=channel_id,
                    mode=mode,
                    review_count=len(source_package_review_items),
                    duration_ms=int(duration_seconds * 1000),
                    token_usage_total=int(tool_summary["usage_totals"]["total_tokens"]),
                    tool_call_count=int(tool_summary["tool_call_count"]),
                    trace_policy=get_settings().agent_trace_policy,
                )
                inc_agent_run_completed(mode)
                observe_agent_run_duration_seconds(mode, duration_seconds)
                observe_agent_token_usage(mode, int(tool_summary["usage_totals"]["total_tokens"]))
                observe_agent_tool_calls(int(tool_summary["tool_call_count"]))
                self._session.flush()
                materialization_scope.commit()
                return result
            selected_candidates = state.get("selected_candidates") or []
            if preparation_id:
                selected_candidates = selected_candidates[:1]
            photo_embedding = photo_diagnostic = None
            photo_novelty = []
            if editorial_photo_policy and selected_candidates:
                from postbridge.services.editorial_photo import choose_photo_topic

                choice = hosted_photo_choice or choose_photo_topic(
                    self._session, tenant_id, channel_id, selected_candidates, provider)
                chosen, photo_embedding, photo_novelty, embedding_usage, photo_diagnostic = choice
                if embedding_usage is not None:
                    state.setdefault("tool_trace", []).append({"tool": "candidate_embedding", "usage": embedding_usage})
                append_run_step(self._session, agent_run_id=run.id, tenant_id=tenant_id,
                    step_name="editorial_photo_topic", status="warning" if photo_diagnostic else "ok",
                    output_payload={"attempts": photo_novelty, "diagnostic": photo_diagnostic})
                selected_candidates = [chosen]
            for candidate in selected_candidates:
                candidate_started_at = datetime.now(UTC)
                row = save_candidate(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    channel_id=channel_id,
                    content_item_id=content_item_id,
                    candidate=candidate,
                )
                append_run_step(
                    self._session,
                    agent_run_id=run.id,
                    tenant_id=tenant_id,
                    step_name="candidate_saved",
                    status="ok",
                    output_payload={
                        "candidate_id": row.id,
                        "headline": row.headline,
                        "topic": row.topic,
                    },
                    started_at=candidate_started_at,
                    completed_at=datetime.now(UTC),
                )
                embedding_text = "\n".join(
                    x for x in [row.headline or "", row.body_markdown or "", row.summary or ""] if x
                ).strip()
                if photo_embedding:
                    model, vector = photo_embedding
                    upsert_content_embedding(self._session, tenant_id=tenant_id, channel_id=channel_id,
                        entity_type="candidate", entity_id=row.id, model_name=model,
                        vector=vector, text_hash=fingerprint_text(embedding_text))
                if embedding_text and not editorial_photo_policy:
                    vector, embedding_usage = provider.invoke_embedding(text=embedding_text)
                    state.setdefault("tool_trace", []).append({"tool": "candidate_embedding", "usage": embedding_usage})
                    upsert_content_embedding(
                        self._session,
                        tenant_id=tenant_id,
                        channel_id=channel_id,
                        entity_type="candidate",
                        entity_id=row.id,
                        model_name=provider.embedding_model_name or provider.model_name,
                        vector=vector,
                        text_hash=fingerprint_text(embedding_text),
                    )
                    similar = find_similar_embeddings(
                        self._session,
                        tenant_id=tenant_id,
                        channel_id=channel_id,
                        vector=vector,
                        entity_type="content_item",
                        top_k=3,
                    )
                    if similar and similar[0]["score"] >= 0.85:
                        row.dedup_summary = (
                            f"embedding near-duplicate with content_item {similar[0]['entity_id']} "
                            f"(score={similar[0]['score']:.2f})"
                        )
                        draft = json.loads(row.risk_flags_json) if row.risk_flags_json else []
                        if "embedding_duplicate" not in draft:
                            draft.append("embedding_duplicate")
                        row.risk_flags_json = json.dumps(draft, ensure_ascii=True)
                        append_run_step(
                            self._session,
                            agent_run_id=run.id,
                            tenant_id=tenant_id,
                            step_name="embedding_duplicate_detected",
                            status="warning",
                            output_payload={
                                "candidate_id": row.id,
                                "matched_entity_id": similar[0]["entity_id"],
                                "similarity_score": similar[0]["score"],
                            },
                        )
                scores_payload = json.loads(row.scores_json) if row.scores_json else {}
                source_bundle_payload = json.loads(row.source_bundle_json) if row.source_bundle_json else {}
                if not isinstance(source_bundle_payload, dict):
                    source_bundle_payload = {"items": source_bundle_payload}
                if isinstance(scores_payload, dict):
                    scores_payload.setdefault("source_count", int(candidate.get("source_quality_summary", {}).get("domains") and len(candidate.get("source_quality_summary", {}).get("domains")) or 0))
                    matched_angle = extract_candidate_angle(candidate)
                    angle_pressure = historical_angle_pressure(
                        self._session,
                        tenant_id=tenant_id,
                        channel_id=channel_id,
                        matched_angle=matched_angle,
                        exclude_candidate_id=row.id,
                    )
                    scores_payload["angle_pressure"] = float(angle_pressure["pressure"])
                    scores_payload["angle_recent_match_count"] = int(angle_pressure["recent_match_count"])
                    if matched_angle:
                        source_bundle_payload["matched_angle"] = matched_angle
                        source_bundle_payload["matched_angle_family"] = canonical_angle_family(matched_angle)
                    source_bundle_payload["angle_pressure"] = angle_pressure
                    if float(angle_pressure["pressure"]) >= 0.35:
                        risk_flags_payload = json.loads(row.risk_flags_json) if row.risk_flags_json else []
                        if isinstance(risk_flags_payload, list) and "repeated_angle" not in risk_flags_payload:
                            risk_flags_payload.append("repeated_angle")
                            row.risk_flags_json = json.dumps(risk_flags_payload, ensure_ascii=True)
                    row.scores_json = json.dumps(scores_payload, ensure_ascii=True)
                    row.source_bundle_json = json.dumps(source_bundle_payload, ensure_ascii=True)
                risk_flags_payload = json.loads(row.risk_flags_json) if row.risk_flags_json else []
                if mode == "topic_scout" and normalized_search_image_mode == "generate":
                    draft_payload = json.loads(row.draft_json) if row.draft_json else {}
                    if isinstance(draft_payload, dict):
                        draft_payload.setdefault(
                            "image_generation_request",
                            {"target": "media", "source": state.get("search_image_mode_source") or "task"},
                        )
                        row.draft_json = json.dumps(draft_payload, ensure_ascii=True)
                    if isinstance(risk_flags_payload, list) and "image_generation_requested" not in risk_flags_payload:
                        risk_flags_payload.append("image_generation_requested")
                        row.risk_flags_json = json.dumps(risk_flags_payload, ensure_ascii=True)
                saved_candidates.append(
                    {
                        "candidate_id": row.id,
                        "headline": row.headline,
                        "topic": row.topic,
                        "status": row.status,
                    }
                )
                if record_editor_timeline:
                    append_agent_editor_candidate_ready(
                        self._session,
                        tenant_id=tenant_id,
                        content_item_id=content_item_id,
                        agent_run_id=run.id,
                        headline=row.headline,
                        topic=row.topic,
                    )
                if editorial_photo_policy:
                    from postbridge.services.editorial_photo import materialize_photo
                    content_id, error = materialize_photo(self._session, agent_task, run, row, candidate.get("layout"),
                        editorial_photo_policy, guardrail_blocked=bool(photo_diagnostic), publish=editorial_photo_publish)
                    error = photo_diagnostic or error
                    step = {"candidate_id": row.id, "content_item_id": content_id, "diagnostic": error,
                            "topic_novelty": photo_novelty}
                    append_run_step(self._session, agent_run_id=run.id, tenant_id=tenant_id,
                                    step_name="editorial_photo_album", status="warning" if error else "ok",
                                    output_payload=step)
                    if error:
                        review = create_review_queue_item(self._session, tenant_id=tenant_id, channel_id=channel_id,
                            agent_run_id=run.id, candidate_id=row.id,
                            review_payload={**build_review_payload(row, autonomy_mode="draft_approval"), **step})
                        review_items.append({"review_item_id": review.id, "candidate_id": row.id, "status": review.status})
                    else:
                        auto_materialized.append(step)
                    continue
                if policy.requires_review:
                    if mode == "post_copilot" and content_item_id and policy.mode == "draft_approval":
                        materialization = materialize_candidate_on_approval(
                            self._session,
                            tenant_id=tenant_id,
                            candidate=row,
                            policy=policy,
                            requester_user_id=agent_task.created_by if agent_task else None,
                        )
                        auto_materialized.append({"candidate_id": row.id, **materialization})
                        append_run_step(
                            self._session,
                            agent_run_id=run.id,
                            tenant_id=tenant_id,
                            step_name="candidate_auto_materialized",
                            status="ok",
                            output_payload={"candidate_id": row.id, **materialization},
                        )
                        continue
                    review_payload = build_review_payload(row, autonomy_mode=policy.mode)
                    review_payload["policy_resolution"] = policy_resolution
                    review_row = create_review_queue_item(
                        self._session,
                        tenant_id=tenant_id,
                        channel_id=channel_id,
                        agent_run_id=run.id,
                        candidate_id=row.id,
                        review_payload=review_payload,
                    )
                    review_items.append(
                        {
                            "review_item_id": review_row.id,
                            "candidate_id": row.id,
                            "status": review_row.status,
                        }
                    )
                    append_run_step(
                        self._session,
                        agent_run_id=run.id,
                        tenant_id=tenant_id,
                        step_name="review_item_created",
                        status="ok",
                        output_payload={
                            "review_item_id": review_row.id,
                            "candidate_id": row.id,
                        },
                    )
                    log_review_item_created(
                        review_row.id,
                        candidate_id=row.id,
                        tenant_id=tenant_id,
                        channel_id=channel_id,
                    )
                    inc_agent_review_item_created()
                    suggested_action = review_payload.get("suggested_review_action")
                    suggested_decision = review_payload.get("suggested_decision")
                    allowed_auto_actions = set(policy.auto_resolve_review_actions or ())
                    preset = review_payload.get("workflow_preset")
                    if isinstance(preset, str) and preset in policy.auto_resolve_review_actions_by_preset:
                        allowed_auto_actions.update(policy.auto_resolve_review_actions_by_preset.get(preset, ()))
                    if (
                        isinstance(suggested_action, str)
                        and suggested_action in allowed_auto_actions
                        and isinstance(suggested_decision, str)
                        and suggested_decision in {"approved", "rejected"}
                    ):
                        resolved_row, materialization = resolve_review_item(
                            self._session,
                            tenant_id=tenant_id,
                            review_item_id=review_row.id,
                            decision=suggested_decision,
                            decision_payload={
                                "reviewer_id": "system:auto",
                                "note": "auto-resolved by workflow preset policy",
                                "review_action": suggested_action,
                                "auto_resolved": True,
                                "workflow_preset": preset,
                            },
                        )
                        review_items[-1]["status"] = resolved_row.status
                        review_items[-1]["auto_resolved"] = True
                        if materialization:
                            auto_materialized.append({"candidate_id": row.id, **materialization})
                        append_run_step(
                            self._session,
                            agent_run_id=run.id,
                            tenant_id=tenant_id,
                            step_name="review_item_auto_resolved",
                            status="ok",
                            output_payload={
                                "review_item_id": review_row.id,
                                "candidate_id": row.id,
                                "decision": suggested_decision,
                                "review_action": suggested_action,
                            },
                        )
                else:
                    guardrail = evaluate_policy_guardrails(
                        policy,
                        scores=scores_payload,
                        risk_flags=risk_flags_payload if isinstance(risk_flags_payload, list) else [],
                    )
                    if guardrail["blocked"]:
                        guardrail_blocks.append(
                            {
                                "candidate_id": row.id,
                                "reasons": guardrail["reasons"],
                            }
                        )
                        if mode == "post_copilot":
                            append_run_step(
                                self._session,
                                agent_run_id=run.id,
                                tenant_id=tenant_id,
                                step_name="auto_publish_guardrail_noted",
                                status="warning",
                                output_payload={
                                    "candidate_id": row.id,
                                    "reasons": guardrail["reasons"],
                                },
                            )
                            materialization = materialize_candidate_on_approval(
                                self._session,
                                tenant_id=tenant_id,
                                candidate=row,
                                policy=policy,
                                requester_user_id=agent_task.created_by if agent_task else None,
                            )
                            auto_materialized.append(
                                {
                                    "candidate_id": row.id,
                                    "guardrail_reasons": guardrail["reasons"],
                                    **materialization,
                                }
                            )
                            append_run_step(
                                self._session,
                                agent_run_id=run.id,
                                tenant_id=tenant_id,
                                step_name="candidate_auto_materialized",
                                status="ok",
                                output_payload={
                                    "candidate_id": row.id,
                                    "guardrail_reasons": guardrail["reasons"],
                                    **materialization,
                                },
                            )
                        else:
                            review_payload = build_review_payload(row, autonomy_mode=policy.mode)
                            review_payload["guardrail_blocked"] = True
                            review_payload["guardrail_reasons"] = guardrail["reasons"]
                            review_payload["policy_resolution"] = policy_resolution
                            review_row = create_review_queue_item(
                                self._session,
                                tenant_id=tenant_id,
                                channel_id=channel_id,
                                agent_run_id=run.id,
                                candidate_id=row.id,
                                review_payload=review_payload,
                            )
                            review_items.append(
                                {
                                    "review_item_id": review_row.id,
                                    "candidate_id": row.id,
                                    "status": review_row.status,
                                }
                            )
                            append_run_step(
                                self._session,
                                agent_run_id=run.id,
                                tenant_id=tenant_id,
                                step_name="auto_publish_guardrail_blocked",
                                status="warning",
                                output_payload={
                                    "candidate_id": row.id,
                                    "reasons": guardrail["reasons"],
                                },
                            )
                            log_review_item_created(
                                review_row.id,
                                candidate_id=row.id,
                                tenant_id=tenant_id,
                                channel_id=channel_id,
                            )
                            inc_agent_review_item_created()
                    else:
                        materialization = materialize_candidate_on_approval(
                            self._session,
                            tenant_id=tenant_id,
                            candidate=row,
                            policy=policy,
                            requester_user_id=agent_task.created_by if agent_task else None,
                            **({"editorial_preparation_id": preparation_id} if preparation_id else {}),
                        )
                        auto_materialized.append({"candidate_id": row.id, **materialization})
                        append_run_step(
                            self._session,
                            agent_run_id=run.id,
                            tenant_id=tenant_id,
                            step_name="candidate_auto_materialized",
                            status="ok",
                            output_payload={"candidate_id": row.id, **materialization},
                        )
            result = {
                "agent_run_id": run.id,
                "mode": mode,
                "status": "awaiting_review" if review_items else "completed",
                "autonomy_mode": policy.mode,
                "policy_resolution": policy_resolution,
                "candidates": saved_candidates,
                "review_items": review_items,
                "source_package_review_items": source_package_review_items,
                "auto_materialized": auto_materialized,
                "guardrail_blocks": guardrail_blocks,
                "tool_trace": state.get("tool_trace") or [],
                "runtime": "openai_agents_sdk",
                "usage_pending": bool(state.get("usage_pending")),
            }
            if mode == "post_copilot" and not timeline_content_item_id:
                for item in auto_materialized:
                    if not isinstance(item, dict):
                        continue
                    created_content_item_id = item.get("content_item_id")
                    if isinstance(created_content_item_id, str) and created_content_item_id.strip():
                        timeline_content_item_id = created_content_item_id.strip()
                        run.content_item_id = timeline_content_item_id
                        break
            append_run_step(
                self._session,
                agent_run_id=run.id,
                tenant_id=tenant_id,
                step_name="run_completed",
                status="ok",
                output_payload={
                    "candidate_count": len(saved_candidates),
                    "review_count": len(review_items),
                    "source_package_review_count": len(source_package_review_items),
                    "auto_materialized_count": len(auto_materialized),
                },
            )
            tool_summary = summarize_tool_trace(state.get("tool_trace") or [])
            duration_seconds = max((datetime.now(UTC) - run_started_at).total_seconds(), 0.0)
            mark_run_completed(
                self._session,
                run,
                trace=state.get("tool_trace") or [],
                result=result,
                review_created=bool(review_items),
                token_usage=tool_summary["usage_totals"],
                schedule_claimed=bool(editorial_photo_policy or research_occurrence_id),
                update_schedule=not preparation_id and run.trigger_type != "manual",
            )
            if mode == "post_copilot" and timeline_content_item_id:
                if not record_editor_timeline:
                    append_agent_editor_run_started(
                        self._session,
                        tenant_id=tenant_id,
                        content_item_id=timeline_content_item_id,
                        agent_run_id=run.id,
                        user_request=user_request,
                    )
                    append_agent_editor_context_loaded(
                        self._session,
                        tenant_id=tenant_id,
                        content_item_id=timeline_content_item_id,
                        agent_run_id=run.id,
                    )
                    if saved_candidates and isinstance(saved_candidates[0], dict):
                        append_agent_editor_candidate_ready(
                            self._session,
                            tenant_id=tenant_id,
                            content_item_id=timeline_content_item_id,
                            agent_run_id=run.id,
                            headline=saved_candidates[0].get("headline"),
                            topic=saved_candidates[0].get("topic"),
                        )
                append_agent_editor_run_completed(
                    self._session,
                    tenant_id=tenant_id,
                    content_item_id=timeline_content_item_id,
                    agent_run_id=run.id,
                    result=result,
                )
            log_agent_run_completed(
                run.id,
                tenant_id=tenant_id,
                channel_id=channel_id,
                mode=mode,
                review_count=len(review_items),
                duration_ms=int(duration_seconds * 1000),
                token_usage_total=int(tool_summary["usage_totals"]["total_tokens"]),
                tool_call_count=int(tool_summary["tool_call_count"]),
                trace_policy=get_settings().agent_trace_policy,
            )
            inc_agent_run_completed(mode)
            observe_agent_run_duration_seconds(mode, duration_seconds)
            observe_agent_token_usage(mode, int(tool_summary["usage_totals"]["total_tokens"]))
            observe_agent_tool_calls(int(tool_summary["tool_call_count"]))
            self._session.flush()
            materialization_scope.commit()
            return result
        except PostbridgeError as exc:
            if materialization_scope is not None:
                materialization_scope.rollback()
            if record_editor_timeline:
                append_ai_chat_error(
                    self._session,
                    tenant_id=tenant_id,
                    content_item_id=content_item_id,
                    agent_run_id=run.id,
                    content="Агент не смог завершить обработку запроса.",
                    payload={"error_code": exc.code, "error_message": exc.message},
                )
            append_run_step(
                self._session,
                agent_run_id=run.id,
                tenant_id=tenant_id,
                step_name="run_failed",
                status="error",
                output_payload={"error_code": exc.code, "error_message": exc.message},
            )
            mark_run_failed(self._session, run, error_code=exc.code, error_message=exc.message)
            self._session.commit()
            log_agent_run_failed(
                run.id,
                tenant_id=tenant_id,
                channel_id=channel_id,
                mode=mode,
                error_code=exc.code,
            )
            inc_agent_run_failed(mode)
            if preparation_id:
                return {"agent_run_id": run.id, "status": "failed", "error_code": exc.code}
            if editorial_photo_slot is not None:
                from postbridge.services.editorial_album_index import AlbumScopeError

                if isinstance(exc, AlbumScopeError):
                    # Emit the existing usage receipt for the preceding SDK generation.
                    # The separately admitted index batch is settled by Hosted.
                    return {"agent_run_id": run.id, "status": "failed", "error_code": exc.code}
            raise
        except Exception as exc:
            if materialization_scope is not None:
                materialization_scope.rollback()
            if record_editor_timeline:
                append_ai_chat_error(
                    self._session,
                    tenant_id=tenant_id,
                    content_item_id=content_item_id,
                    agent_run_id=run.id,
                    content="Агент завершился с внутренней ошибкой.",
                    payload={
                        "error_code": "INTERNAL_AGENT_RUN_FAILED",
                        "error_message": f"{type(exc).__name__}: {exc}",
                    },
                )
            append_run_step(
                self._session,
                agent_run_id=run.id,
                tenant_id=tenant_id,
                step_name="run_failed",
                status="error",
                output_payload={
                    "error_code": "INTERNAL_AGENT_RUN_FAILED",
                    "error_message": f"{type(exc).__name__}: {exc}",
                },
            )
            mark_run_failed(
                self._session,
                run,
                error_code="INTERNAL_AGENT_RUN_FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            self._session.commit()
            log_agent_run_failed(
                run.id,
                tenant_id=tenant_id,
                channel_id=channel_id,
                mode=mode,
                error_code="INTERNAL_AGENT_RUN_FAILED",
            )
            inc_agent_run_failed(mode)
            if preparation_id:
                return {"agent_run_id": run.id, "status": "failed", "error_code": "INTERNAL_AGENT_RUN_FAILED"}
            raise

    @staticmethod
    def parse_task_config(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}
