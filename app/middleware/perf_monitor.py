"""PERF-MON (Performance & Scalability Guide s9/s10): query and API timing.

Per request (pure ASGI, no body buffering):
  * wall time, number of SQL statements and time spent in them;
  * `Server-Timing: app;dur=..., db;dur=...;desc="N queries"` + `X-Response-Time`
    headers (visible in the browser's Network tab);
  * a WARNING log line for requests slower than SLOW_REQUEST_MS, or that ran
    more than MANY_QUERIES_WARN statements (N+1 pattern);
  * rolling per-route statistics (count, avg, p95, max, avg queries) kept in
    process memory, served to super admins at GET /api/admin/perf/routes.

Per SQL statement (SQLAlchemy engine events, see install_query_timing):
  * statements slower than SLOW_QUERY_MS are logged (SQL text truncated, bound
    parameters never logged -- they can hold personal data).

Only the route TEMPLATE (/api/employees/{employee_id}) is recorded, never the
query string (it can carry tokens) or concrete ids.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from contextvars import ContextVar

logger = logging.getLogger("hrms.perf")

# [query_count, db_seconds] for the request being served (None outside one).
_req_db: ContextVar[list | None] = ContextVar("perf_req_db", default=None)

_ID_SEGMENT = re.compile(
    r"/(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|\d+)(?=/|$)"
)
_SAMPLES_PER_ROUTE = 200
_MAX_ROUTES = 2000


class _RouteStats:
    __slots__ = ("count", "errors", "total_ms", "max_ms", "total_queries", "samples")

    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.total_ms = 0.0
        self.max_ms = 0.0
        self.total_queries = 0
        self.samples: deque[float] = deque(maxlen=_SAMPLES_PER_ROUTE)


_stats: dict[str, _RouteStats] = {}
_stats_lock = threading.Lock()


def _route_key(scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None) or _ID_SEGMENT.sub("/{id}", scope.get("path") or "")
    return f'{scope.get("method", "")} {path}'


def _record(key: str, ms: float, queries: int, status: int) -> None:
    with _stats_lock:
        s = _stats.get(key)
        if s is None:
            if len(_stats) >= _MAX_ROUTES:
                return
            s = _stats[key] = _RouteStats()
        s.count += 1
        s.errors += status >= 500
        s.total_ms += ms
        s.max_ms = max(s.max_ms, ms)
        s.total_queries += queries
        s.samples.append(ms)


def route_stats(min_count: int = 1, limit: int = 100) -> list[dict]:
    """Slowest routes first (by p95)."""
    out = []
    with _stats_lock:
        items = list(_stats.items())
        snap = [(k, s.count, s.errors, s.total_ms, s.max_ms, s.total_queries, sorted(s.samples)) for k, s in items]
    for key, count, errors, total_ms, max_ms, total_q, samples in snap:
        if count < min_count or not samples:
            continue
        p = lambda q: samples[min(len(samples) - 1, int(q * len(samples)))]  # noqa: E731
        out.append({
            "route": key, "count": count, "errors_5xx": errors,
            "avg_ms": round(total_ms / count, 1), "p50_ms": round(p(0.50), 1),
            "p95_ms": round(p(0.95), 1), "max_ms": round(max_ms, 1),
            "avg_queries": round(total_q / count, 1),
        })
    out.sort(key=lambda r: r["p95_ms"], reverse=True)
    return out[:limit]


def reset_stats() -> None:
    with _stats_lock:
        _stats.clear()


def install_query_timing(engine, settings) -> None:
    """Counts every statement into the current request and logs slow ones."""
    from sqlalchemy import event

    slow_s = max(0, settings.slow_query_ms) / 1000.0

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        conn.info.setdefault("perf_t0", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        stack = conn.info.get("perf_t0")
        if not stack:
            return
        elapsed = time.perf_counter() - stack.pop()
        acc = _req_db.get()
        if acc is not None:
            acc[0] += 1
            acc[1] += elapsed
        if slow_s and elapsed >= slow_s:
            sql = " ".join(statement.split())
            logger.warning("slow query %.0f ms: %s", elapsed * 1000, sql[:500])

    @event.listens_for(engine, "handle_error")
    def _error(ctx):
        stack = ctx.connection.info.get("perf_t0") if ctx.connection is not None else None
        if stack:
            stack.pop()


class PerfMonitorMiddleware:
    def __init__(self, app, settings):
        self.app = app
        self.enabled = settings.perf_monitor_enabled
        self.slow_ms = settings.slow_request_ms
        self.many_queries = settings.many_queries_warn

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return
        t0 = time.perf_counter()
        acc = [0, 0.0]
        token = _req_db.set(acc)
        status = 500

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                app_ms = (time.perf_counter() - t0) * 1000
                headers = list(message.get("headers", []))
                headers.append((b"server-timing", (
                    f'app;dur={app_ms:.1f}, db;dur={acc[1] * 1000:.1f};desc="{acc[0]} queries"'
                ).encode()))
                headers.append((b"x-response-time", f"{app_ms:.1f}ms".encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _req_db.reset(token)
            ms = (time.perf_counter() - t0) * 1000
            key = _route_key(scope)
            _record(key, ms, acc[0], status)
            if ms >= self.slow_ms or acc[0] >= self.many_queries:
                logger.warning(
                    "slow request %s -> %s in %.0f ms (%d queries, %.0f ms in DB)",
                    key, status, ms, acc[0], acc[1] * 1000,
                )
