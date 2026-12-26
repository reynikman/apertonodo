from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sentry_sdk import Client
from sentry_sdk.transport import HttpTransport
from urllib3.exceptions import HTTPError

from app.guard import ApiKeyGuard

logger = logging.getLogger("apertonodo")
MAX_BODY_BYTES = 256 * 1024
REPORT_FIELDS = frozenset({"kind", "screen", "app_version", "os", "frames", "function", "file", "line"})

DEFAULT_USER_QUOTA = 20
DEFAULT_GLOBAL_QUOTA = 120
DEFAULT_QUOTA_WINDOW_S = 300.0
DEFAULT_DEDUP_WINDOW_S = 60.0
DEFAULT_GLOBAL_EVENT_BURST = 5
DEFAULT_QUEUE_SIZE = 32
MAX_TRACKED_SUBJECTS = 4096
MAX_TRACKED_DEDUP_KEYS = 2048


class ReportFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    function: str = Field(pattern=r"^[A-Za-z0-9_.<> $-]{1,200}$", max_length=200)
    file: str = Field(pattern=r"^(package:|dart:|web:|desktop:)[A-Za-z0-9_./-]{1,200}$", max_length=208)
    line: int = Field(ge=0, strict=True)


class AppReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$", max_length=64)
    screen: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$", max_length=64)
    app_version: str = Field(pattern=r"^[0-9A-Za-z.+-]{1,32}$", max_length=32)
    os: str = Field(pattern=r"^[0-9A-Za-z .+-]{1,32}$", max_length=32)
    frames: list[ReportFrame] = Field(max_length=100)


class ReportRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def private_errors(request: Request) -> Response:
            chunks = []
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    return JSONResponse({"detail": "Report too large"}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # Even an extra field's name can contain private text. Never
                # return input, ctx, or a location supplied by the caller.
                errors = [
                    {
                        "type": error["type"],
                        "loc": [
                            part if isinstance(part, int) or part == "body" or part in REPORT_FIELDS else "field"
                            for part in error["loc"]
                        ],
                        "msg": error["msg"],
                    }
                    for error in exc.errors()
                ]
                return JSONResponse({"detail": errors}, status_code=422)

        return private_errors


class ReportTransport(HttpTransport):
    TIMEOUT = 1

    def _get_pool_options(self) -> dict[str, Any]:
        options = super()._get_pool_options()
        options["retries"] = 0
        return options

    def _request(self, *args: Any, **kwargs: Any) -> Any:
        try:
            response = super()._request(*args, **kwargs)
            if response.status >= 400:
                response.close()
                raise HTTPError("Report collector refused the event")
            return response
        except Exception as exc:
            logger.warning("report failed %s", type(exc).__name__)
            raise


def _only_report_fields(event: Any, hint: Any) -> Any:
    return {
        key: event[key]
        for key in ("event_id", "timestamp", "level", "message", "tags", "release", "platform", "exception")
        if key in event
    }


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) and val >= minimum else default
    except ValueError:
        return default


class ReportDispatcher:
    """Lifecycle-scoped Sentry client with per-user/global quotas, dedup, and bounded queue."""

    def __init__(
        self,
        *,
        user_quota: int | None = None,
        global_quota: int | None = None,
        quota_window_s: float | None = None,
        dedup_window_s: float | None = None,
        global_event_burst: int | None = None,
        queue_size: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._user_quota = user_quota
        self._global_quota = global_quota
        self._quota_window_s = quota_window_s
        self._dedup_window_s = dedup_window_s
        self._global_event_burst = global_event_burst
        self._queue_size = queue_size
        self._clock = clock

        self._lock = threading.Lock()
        self._client: Client | None = None
        self._client_dsn: str = ""
        self._global_hits: deque[float] = deque()
        self._user_hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._user_dedup: OrderedDict[tuple[Any, ...], float] = OrderedDict()
        self._global_dedup: OrderedDict[tuple[Any, ...], deque[float]] = OrderedDict()

    def _cfg(self) -> tuple[int, int, float, float, int, int]:
        return (
            self._user_quota if self._user_quota is not None else _env_int("APP_REPORTS_USER_QUOTA", DEFAULT_USER_QUOTA),
            self._global_quota if self._global_quota is not None else _env_int("APP_REPORTS_GLOBAL_QUOTA", DEFAULT_GLOBAL_QUOTA),
            self._quota_window_s if self._quota_window_s is not None else _env_float("APP_REPORTS_WINDOW_S", DEFAULT_QUOTA_WINDOW_S, 1.0),
            self._dedup_window_s if self._dedup_window_s is not None else _env_float("APP_REPORTS_DEDUP_WINDOW_S", DEFAULT_DEDUP_WINDOW_S, 0.0),
            self._global_event_burst if self._global_event_burst is not None else _env_int("APP_REPORTS_GLOBAL_EVENT_BURST", DEFAULT_GLOBAL_EVENT_BURST),
            self._queue_size if self._queue_size is not None else _env_int("APP_REPORTS_QUEUE_SIZE", DEFAULT_QUEUE_SIZE),
        )

    @staticmethod
    def _prune(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _get_or_create_client_locked(self, dsn: str, queue_size: int) -> tuple[Client, Client | None]:
        if self._client is not None and self._client_dsn == dsn:
            return self._client, None
        old_client = self._client
        self._client = Client(
            dsn=dsn,
            transport=ReportTransport,
            default_integrations=False,
            auto_enabling_integrations=False,
            send_default_pii=False,
            include_local_variables=False,
            max_request_body_size="never",
            max_breadcrumbs=0,
            traces_sample_rate=0,
            enable_backpressure_handling=False,
            send_client_reports=False,
            auto_session_tracking=False,
            transport_queue_size=queue_size,
            shutdown_timeout=1.0,
            before_send=_only_report_fields,
        )
        self._client_dsn = dsn
        return self._client, old_client

    @staticmethod
    def _queue_is_full(client: Client, queue_size: int) -> bool:
        transport = getattr(client, "transport", None)
        worker = getattr(transport, "_worker", None)
        queue = getattr(worker, "_queue", None)
        if queue is None:
            return False
        try:
            return bool(queue.full() or queue.qsize() >= queue_size)
        except Exception:
            return False

    def submit(self, dsn: str, subject_key: str, body: AppReport) -> tuple[int, dict[str, Any], dict[str, str]]:
        user_quota, global_quota, quota_window_s, dedup_window_s, global_event_burst, queue_size = self._cfg()
        now = self._clock()
        quota_cutoff = now - quota_window_s
        dedup_cutoff = now - dedup_window_s

        first_file = body.frames[0].file if body.frames else ""
        first_line = body.frames[0].line if body.frames else 0
        event_sig = (body.kind, body.screen, body.app_version, body.os, first_file, first_line)
        user_sig = (subject_key, *event_sig)

        old_client: Client | None = None
        with self._lock:
            # 1. Per-user sliding-window quota
            u_bucket = self._user_hits.get(subject_key)
            if u_bucket is None:
                u_bucket = deque()
                self._user_hits[subject_key] = u_bucket
                while len(self._user_hits) > MAX_TRACKED_SUBJECTS:
                    self._user_hits.popitem(last=False)
            else:
                self._user_hits.move_to_end(subject_key)
            self._prune(u_bucket, quota_cutoff)
            if len(u_bucket) >= user_quota:
                retry_after = max(1, int(math.ceil(quota_window_s - (now - u_bucket[0]))))
                return 429, {"status": "rate_limited"}, {"Retry-After": str(retry_after)}

            # 2. Global server-wide budget
            self._prune(self._global_hits, quota_cutoff)
            if len(self._global_hits) >= global_quota:
                retry_after = max(1, int(math.ceil(quota_window_s - (now - self._global_hits[0]))))
                return 429, {"status": "rate_limited"}, {"Retry-After": str(retry_after)}

            # 3. Per-user & global identical-event deduplication
            if dedup_window_s > 0:
                last_seen = self._user_dedup.get(user_sig)
                if last_seen is not None and last_seen > dedup_cutoff:
                    self._user_dedup.move_to_end(user_sig)
                    u_bucket.append(now)
                    self._global_hits.append(now)
                    return 202, {"status": "deduplicated"}, {}

                g_sig_hits = self._global_dedup.get(event_sig)
                if g_sig_hits is not None:
                    self._prune(g_sig_hits, dedup_cutoff)
                    if len(g_sig_hits) >= global_event_burst:
                        self._global_dedup.move_to_end(event_sig)
                        u_bucket.append(now)
                        self._global_hits.append(now)
                        return 202, {"status": "deduplicated"}, {}

            # Reserve quota & dedup slot
            u_bucket.append(now)
            self._global_hits.append(now)
            if dedup_window_s > 0:
                self._user_dedup[user_sig] = now
                self._user_dedup.move_to_end(user_sig)
                while len(self._user_dedup) > MAX_TRACKED_DEDUP_KEYS:
                    self._user_dedup.popitem(last=False)

                g_sig_hits = self._global_dedup.get(event_sig)
                if g_sig_hits is None:
                    g_sig_hits = deque()
                    self._global_dedup[event_sig] = g_sig_hits
                    while len(self._global_dedup) > MAX_TRACKED_DEDUP_KEYS:
                        self._global_dedup.popitem(last=False)
                else:
                    self._global_dedup.move_to_end(event_sig)
                g_sig_hits.append(now)

            client, old_client = self._get_or_create_client_locked(dsn, queue_size)
            if self._queue_is_full(client, queue_size):
                return 202, {"status": "dropped"}, {}

        if old_client is not None:
            try:
                old_client.close(timeout=0.5)
            except Exception:
                pass

        if first_file.startswith("web:"):
            platform = "javascript"
        elif first_file.startswith("desktop:"):
            platform = "native"
        else:
            platform = "dart"

        event: Any = {
            "level": "error",
            "message": body.kind,
            "tags": {"screen": body.screen, "os": body.os},
            "release": body.app_version,
            "platform": platform,
            "exception": {
                "values": [
                    {
                        "type": body.kind,
                        "stacktrace": {
                            "frames": [
                                {"function": frame.function, "filename": frame.file, "lineno": frame.line}
                                for frame in body.frames
                            ]
                        },
                    }
                ]
            },
        }
        try:
            client.capture_event(event)
        except Exception as exc:
            logger.warning("report failed %s", type(exc).__name__)
        return 202, {"status": "accepted"}, {}

    def close(self, timeout: float = 1.0) -> None:
        with self._lock:
            client = self._client
            self._client = None
            self._client_dsn = ""
        if client is not None:
            try:
                client.close(timeout=timeout)
            except Exception:
                pass


def _subject_key(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if isinstance(user, dict) and user.get("id"):
        return f"user:{user['id']}"
    bearer_hash = getattr(request.state, "bearer_hash", None)
    if bearer_hash:
        return f"bearer:{str(bearer_hash)[:16]}"
    return "api-key"


def install_app_reports(app: FastAPI, api_key: str | None = None) -> ReportDispatcher:
    # create_app(api_key=None) leaves other fixture routes unlocked. Reports
    # always use the same key check; UserGuard validates Bearer before routing.
    guard = ApiKeyGuard(app, key=api_key if api_key is not None else os.environ.get("MUSIC_API_KEY", ""))
    dispatcher = ReportDispatcher()
    app.state.report_dispatcher = dispatcher

    def locked(request: Request) -> None:
        if not guard._allowed(dict(request.scope)):
            raise HTTPException(status_code=401, detail="Unauthorized")

    router = APIRouter(route_class=ReportRoute, dependencies=[Depends(locked)])

    @router.post("/v1/reports", status_code=202)
    def report(request: Request, body: AppReport) -> JSONResponse:
        dsn = os.environ.get("GLITCHTIP_MOBILE_DSN", "").strip()
        if not dsn:
            return JSONResponse({"status": "reports_off"}, status_code=503)
        logger.info("report %s", body.kind)
        status_code, payload, headers = dispatcher.submit(dsn, _subject_key(request), body)
        return JSONResponse(payload, status_code=status_code, headers=headers)

    app.include_router(router)
    return dispatcher
