#!/usr/bin/env python3
"""Start one shared private release after Core CI and track its CD result."""

from datetime import UTC
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

REPOSITORY = "msrv-tech/postbridge-saas"
WORKFLOW = f"repos/{REPOSITORY}/actions/workflows/deploy.yml"
TRACKING_TIMEOUT = 225 * 60
PREFLIGHT_TIMEOUT = 120
NOT_FOUND_GRACE = 45
MAX_NOT_FOUND_READS = 5
MAX_TRANSIENT_READS = 5
ACTIVE_STATES = {"queued", "waiting", "pending", "requested", "in_progress"}
CONCLUSIONS = {
    "action_required", "cancelled", "failure", "neutral", "skipped", "stale",
    "startup_failure", "success", "timed_out",
}


class HTTPFailure(RuntimeError):
    def __init__(self, status, headers=None):
        super().__init__(f"GitHub request failed (HTTP {status})")
        self.status = status
        self.headers = {key.lower(): str(value).strip() for key, value in (headers or {}).items()}


class TransportFailure(RuntimeError):
    pass


class InvalidResponse(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(NoRedirect)


def workflow(region):
    if region not in {"both", "ru", "io"}:
        raise ValueError("Unknown production region")
    return WORKFLOW


def api(path, method="GET", body=None, *, timeout=30):
    """Make one request. The known-run tracker owns all polling retries."""
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise RuntimeError("The production dispatch credential is not configured")
    request = urllib.request.Request(
        "https://api.github.com/" + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "X-GitHub-Api-Version": "2026-03-10"},
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            limit = 1024 * 1024
            content = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        with error:
            selected_headers = {name: error.headers[name] for name in (
                "Retry-After", "X-RateLimit-Remaining", "X-RateLimit-Reset",
            ) if error.headers is not None and name in error.headers}
        raise HTTPFailure(error.code, selected_headers) from None
    except (OSError, http.client.HTTPException):
        raise TransportFailure("GitHub request did not return a readable response") from None
    if len(content) > limit:
        raise InvalidResponse("GitHub response exceeds the size limit")
    try:
        return json.loads(content) if content else {}
    except (ValueError, UnicodeError):
        raise InvalidResponse("GitHub response is not valid JSON") from None


def _server_delays(headers, now):
    """Interpret only recognized rate headers, without using provider text."""
    retry_after = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]+", retry_after):
        delay = float(retry_after)
    else:
        try:
            stamp = parsedate_to_datetime(retry_after)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            delay = max(0, stamp.timestamp() - now)
        except (ValueError, TypeError, OverflowError, OSError):
            delay = None
    limit_hit = headers.get("x-ratelimit-remaining") == "0"
    reset = headers.get("x-ratelimit-reset", "")
    waits = [delay] if delay is not None else []
    if limit_hit and re.fullmatch(r"[0-9]+", reset):
        waits.append(max(0, float(reset) - now))
    return delay is not None or limit_hit, waits


def _transient_delay(error, failures, now):
    delay = min(2 ** min(failures - 1, 4), 15)
    if not isinstance(error, HTTPFailure):
        return delay
    signaled, waits = _server_delays(error.headers, now)
    if error.status == 429 or (error.status == 403 and signaled):
        return max(delay, max(waits) if waits else 60 * 2 ** (failures - 1))
    if 500 <= error.status < 600:
        return max([delay, *waits])
    return None


def check_access(fetch=api, pause=time.sleep, *, clock=time.monotonic, wall_clock=time.time):
    deadline = clock() + PREFLIGHT_TIMEOUT
    for failures in range(1, MAX_TRANSIENT_READS + 1):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        try:
            info = api(WORKFLOW, timeout=min(30, remaining)) if fetch is api else fetch(WORKFLOW)
        except (HTTPFailure, TransportFailure, OSError, http.client.HTTPException) as error:
            delay = _transient_delay(error, failures, wall_clock())
            if failures == MAX_TRANSIENT_READS or delay is None or clock() + delay >= deadline:
                break
            pause(delay)
        else:
            if clock() >= deadline:
                break
            if not isinstance(info, dict) or info.get("state") != "active":
                raise RuntimeError("A private deployment workflow is not active")
            return
    raise RuntimeError("Private production workflow access could not be verified")


def _run_state(run, run_id):
    if not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] != run_id:
        raise RuntimeError("tracking_unavailable: GitHub did not return the acknowledged workflow run; deployment_outcome=unobserved")
    if "repository" in run:
        repo = run["repository"]
        if not isinstance(repo, dict) or repo.get("full_name") != REPOSITORY:
            raise RuntimeError("tracking_unavailable: GitHub returned a different repository; deployment_outcome=unobserved")
    status, conclusion = run.get("status"), run.get("conclusion")
    if isinstance(status, str) and status in ACTIVE_STATES and conclusion is None:
        return status, conclusion
    if status == "completed" and isinstance(conclusion, str) and conclusion in CONCLUSIONS:
        return status, conclusion
    raise RuntimeError("tracking_unavailable: invalid GitHub workflow state; deployment_outcome=unobserved")


def trigger_and_wait(sha, fetch=api, pause=time.sleep, attempts=1350, region="both",
                     *, clock=time.monotonic, wall_clock=time.time, timeout=TRACKING_TIMEOUT):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("A full Core commit SHA is required")
    if type(attempts) is not int or attempts < 1 or not 0 < timeout <= TRACKING_TIMEOUT:
        raise ValueError("A finite positive tracking budget is required")
    dispatch_path = workflow(region) + "/dispatches"
    try:
        dispatched = fetch(dispatch_path, "POST", {"ref": "main", "inputs": {"core_sha": sha, "target": region}})
    except (RuntimeError, OSError, http.client.HTTPException):
        raise RuntimeError("dispatch_unconfirmed: inspect existing private release history; deployment_outcome=unobserved") from None
    run_id = dispatched.get("workflow_run_id") if isinstance(dispatched, dict) else None
    if type(run_id) is not int or run_id <= 0:
        raise RuntimeError("dispatch_unconfirmed: no valid acknowledged workflow run ID; deployment_outcome=unobserved")

    run_path = f"repos/{REPOSITORY}/actions/runs/{run_id}"
    print(f"{region.upper()} release: https://github.com/{REPOSITORY}/actions/runs/{run_id}", flush=True)
    deadline = clock() + timeout
    not_found_deadline = None
    missing_reads = transient_reads = 0
    last = None
    for attempt in range(attempts):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        delay, retry_deadline, issue = 10, deadline, None
        try:
            run = api(run_path, timeout=min(30, remaining)) if fetch is api else fetch(run_path)
        except (HTTPFailure, TransportFailure, OSError, http.client.HTTPException) as error:
            http_status = error.status if isinstance(error, HTTPFailure) else None
            issue = f"HTTP {http_status}" if http_status is not None else "transport response unavailable"
            if http_status == 404:
                missing_reads += 1
                if not_found_deadline is None:
                    not_found_deadline = clock() + NOT_FOUND_GRACE
                retry_deadline = min(deadline, not_found_deadline)
                delay = 2 ** missing_reads
                allowed = missing_reads < MAX_NOT_FOUND_READS
            else:
                transient_reads += 1
                delay = _transient_delay(error, transient_reads, wall_clock())
                allowed = delay is not None and transient_reads < MAX_TRANSIENT_READS
        except InvalidResponse:
            raise RuntimeError("tracking_unavailable: invalid GitHub response; deployment_outcome=unobserved") from None
        else:
            if clock() >= deadline:
                break
            state = _run_state(run, run_id)
            if state != last:
                print(f"{region.upper()} workflow: {state[0]} / {state[1] or 'pending'}", flush=True)
                last = state
            if state[0] == "completed":
                if state[1] != "success":
                    raise RuntimeError(f"observed_workflow_failed: {state[1]}")
                print(f"observed_success: {region.upper()} workflow run {run_id}", flush=True)
                return run_id
        can_wait = (attempt + 1 < attempts and delay is not None and math.isfinite(delay)
                    and clock() + delay < retry_deadline)
        if issue and (not allowed or not can_wait):
            raise RuntimeError(f"tracking_unavailable: {issue}; deployment_outcome=unobserved")
        if not can_wait:
            break
        pause(delay)
    raise RuntimeError("tracking_timeout: the run may still be active; deployment_outcome=unobserved")


if __name__ == "__main__":
    try:
        if "--check-access" in sys.argv:
            check_access()
            print("Private production workflow access verified")
        else:
            trigger_and_wait(os.environ.get("CORE_SHA", os.environ.get("GITHUB_SHA", "")),
                             region=os.environ.get("DEPLOY_REGION", "both"))
    except (RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
