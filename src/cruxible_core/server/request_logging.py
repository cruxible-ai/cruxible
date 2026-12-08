"""Structured runtime request logging for the HTTP server."""

from __future__ import annotations

import io
import logging
import re
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

import structlog
from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cruxible_core.server.config import get_server_log_path

ACCESS_LOGGER_NAME = "cruxible.server.access"
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_log = structlog.get_logger("cruxible.server.requests")
_DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
_DEFAULT_LOG_BACKUP_COUNT = 5
SLOW_REQUEST_WARNING_MS = 500.0
LARGE_RESPONSE_WARNING_BYTES = 2 * 1024 * 1024
_request_log_failure_warned = False


class _RotatingFileLogSink(io.TextIOBase):
    """Append-only text sink with small built-in log rotation."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_bytes: int = _DEFAULT_LOG_MAX_BYTES,
        backup_count: int = _DEFAULT_LOG_BACKUP_COUNT,
    ) -> None:
        super().__init__()
        self._path = Path(path)
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._lock = threading.Lock()
        self._file: io.TextIOWrapper | None = None

    @property
    def path(self) -> Path:
        return self._path

    def writable(self) -> bool:
        return True

    def write(self, message: str) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed request log sink")
        with self._lock:
            try:
                self._rotate_before_write(message)
                return self._open().write(message)
            except Exception:
                self._close_file()
                raise

    def flush(self) -> None:
        if self.closed:
            return
        with self._lock:
            try:
                if self._file is not None:
                    self._file.flush()
            except Exception:
                self._close_file()
                raise

    def close(self) -> None:
        with self._lock:
            self._close_file()
        super().close()

    def _open(self) -> io.TextIOWrapper:
        if self._file is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self._path.open("a", encoding="utf-8", buffering=1)
        return self._file

    def _close_file(self) -> None:
        if self._file is None:
            return
        try:
            self._file.close()
        finally:
            self._file = None

    def _rotate_before_write(self, message: str) -> None:
        if self._max_bytes <= 0:
            return
        current_size = self._current_size()
        incoming_size = len(message.encode("utf-8"))
        if current_size > 0 and current_size + incoming_size > self._max_bytes:
            self._rotate()

    def _current_size(self) -> int:
        if self._file is not None:
            self._file.flush()
        try:
            return self._path.stat().st_size
        except FileNotFoundError:
            return 0

    def _rotate(self) -> None:
        self._close_file()
        if not self._path.exists():
            return
        if self._backup_count <= 0:
            self._path.unlink()
            return
        oldest = self._backup_path(self._backup_count)
        oldest.unlink(missing_ok=True)
        for index in range(self._backup_count - 1, 0, -1):
            source = self._backup_path(index)
            if source.exists():
                source.replace(self._backup_path(index + 1))
        self._path.replace(self._backup_path(1))

    def _backup_path(self, index: int) -> Path:
        return self._path.with_name(f"{self._path.name}.{index}")


def configure_request_logging(
    log_path: str | Path | None = None,
    *,
    max_bytes: int = _DEFAULT_LOG_MAX_BYTES,
    backup_count: int = _DEFAULT_LOG_BACKUP_COUNT,
) -> Path:
    """Configure production server request logs as durable JSON lines."""
    resolved_log_path = (
        Path(log_path).expanduser().resolve() if log_path is not None else get_server_log_path()
    )
    sink = _RotatingFileLogSink(
        resolved_log_path,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=cast(TextIO, sink)),
        # Not cached: a cache-bound logger survives later structlog.configure
        # calls, which permanently detaches request logs from any
        # reconfiguration (observed as test-order-dependent log capture).
        cache_logger_on_first_use=False,
    )
    return resolved_log_path


def mark_request_received(request: Request) -> None:
    """Stamp the request's arrival so its log line can carry ``duration_ms``."""
    request.state.received_at = time.perf_counter()


def _duration_ms(request: Request) -> float | None:
    received_at = getattr(request.state, "received_at", None)
    if not isinstance(received_at, float):
        return None
    return round((time.perf_counter() - received_at) * 1000, 1)


def log_runtime_request(
    request: Request,
    *,
    status: int,
    auth_context: Any,
    operation_id: str | None = None,
    error_type: str | None = None,
) -> None:
    """Emit one safe structured log event for a runtime HTTP request."""
    fields: dict[str, Any] = {
        "method": request.method,
        "route": _request_route(request),
        "status": status,
        "credential_id": _context_field(auth_context, "credential_id", "anonymous"),
        "credential_label": _context_field(auth_context, "credential_label", "anonymous"),
        "principal_id": _context_field(auth_context, "principal_id", None),
        "credential_type": _context_field(auth_context, "credential_type", "anonymous"),
        "role": _context_field(auth_context, "role", None),
        "instance_scope": _context_field(auth_context, "instance_scope", None),
        "instance_id": _request_instance_id(request),
    }
    resolved_operation_id = operation_id or getattr(request.state, "operation_id", None)
    if resolved_operation_id is not None:
        fields["operation_id"] = str(resolved_operation_id)
    if error_type is not None:
        fields["error_type"] = error_type
    # Wall time from the middleware's first look at the request to this line:
    # auth, the handler (on the loop or in the threadpool) and serialization.
    duration_ms = _duration_ms(request)
    if duration_ms is not None:
        fields["duration_ms"] = duration_ms
    _emit("runtime_request", fields)


def _emit(event: str, fields: dict[str, Any]) -> None:
    """Write one log event, swallowing any sink failure.

    Request logging must never take down request handling. Catch broadly so a
    dead log sink degrades to a dropped log line rather than a failed request.
    """
    try:
        _log.info(event, **fields)
    except Exception as exc:
        _warn_request_log_failure_once(exc)


def _warn_request_log_failure_once(exc: Exception) -> None:
    """Emit one best-effort warning when request logs can no longer be written."""
    global _request_log_failure_warned
    if _request_log_failure_warned:
        return
    _request_log_failure_warned = True
    try:
        print(
            "Warning: Cruxible request log sink failed; runtime request logs "
            f"may be dropped ({exc.__class__.__name__}: {exc})",
            file=sys.stderr,
        )
    except Exception:
        pass


def _context_field(auth_context: Any, field: str, default: str | None) -> str | None:
    if auth_context is None:
        return default
    value = getattr(auth_context, field, default)
    if value is None:
        return None
    return str(value)


def _request_route(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return request.url.path


def _request_instance_id(request: Request) -> str | None:
    value = request.path_params.get("instance_id")
    if value is None:
        return None
    return str(value)


def _sanitize_access_token(value: str) -> str:
    return _CONTROL_CHARS_RE.sub("", value)


def format_access_log_line(
    *,
    timestamp: str,
    client: str,
    method: str,
    path: str,
    http_version: str,
    status: int,
    duration_ms: float,
) -> str:
    """Format one single-line timed HTTP access log entry without query strings or secrets."""

    safe_client = _sanitize_access_token(client) or "-"
    safe_method = _sanitize_access_token(method) or "UNKNOWN"
    # Strip any query component defensively so tokens in query params can never leak.
    safe_path = _sanitize_access_token(path.split("?", 1)[0]) or "/"
    safe_version = _sanitize_access_token(http_version) or "1.1"
    return (
        f'{timestamp} INFO {safe_client} "{safe_method} {safe_path} HTTP/{safe_version}" '
        f"{status} {duration_ms:.1f}ms"
    )


class _AccessLogStreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """StreamHandler that drops access log records once its target stream closes."""

    def emit(self, record: logging.LogRecord) -> None:
        stream = self.stream
        if stream is None or getattr(stream, "closed", False):
            return
        super().emit(record)

    def handleError(self, record: logging.LogRecord) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, ValueError) and getattr(self.stream, "closed", False):
            return
        super().handleError(record)


def configure_access_logging(stream: TextIO | None = None) -> logging.Logger:
    """Configure daemon HTTP access logs with ISO/UTC timestamps and per-request latency."""

    logger = logging.getLogger(ACCESS_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        if getattr(existing, "_cruxible_access_handler", False):
            logger.removeHandler(existing)
    handler = _AccessLogStreamHandler(sys.stderr if stream is None else stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._cruxible_access_handler = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    return logger


def _scope_client_label(scope: Scope) -> str:
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        host = str(client[0]) if client[0] else ""
        port = client[1] if len(client) > 1 else None
        if host and port:
            return f"{host}:{port}"
        if host:
            return host
    return "unix"


class TimedAccessLogMiddleware:
    """Pure ASGI middleware emitting ISO/UTC timestamped HTTP access logs with duration_ms.

    Replaces uvicorn's untimed default access log (``access_log=False``). Logs
    only client address, HTTP method, URL path (never query string, headers,
    bearer tokens, or bodies), status code, and wall-clock latency in ms.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        slow_request_ms: float = SLOW_REQUEST_WARNING_MS,
        large_response_bytes: int = LARGE_RESPONSE_WARNING_BYTES,
    ) -> None:
        self.app = app
        self._slow_request_ms = slow_request_ms
        self._large_response_bytes = large_response_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status_code = 500
        response_bytes = 0

        async def _send_wrapper(message: Message) -> None:
            nonlocal status_code, response_bytes
            msg_type = message["type"]
            if msg_type == "http.response.start":
                status_code = int(message["status"])
            elif msg_type == "http.response.body":
                body = message.get("body")
                if body:
                    response_bytes += len(body)
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        finally:
            try:
                duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
                method = _sanitize_access_token(str(scope.get("method", "UNKNOWN"))) or "UNKNOWN"
                raw_path = str(scope.get("path", "/"))
                safe_path = _sanitize_access_token(raw_path.split("?", 1)[0]) or "/"
                logger = logging.getLogger(ACCESS_LOGGER_NAME)
                if logger.isEnabledFor(logging.INFO):
                    timestamp = (
                        datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
                    )
                    line = format_access_log_line(
                        timestamp=timestamp,
                        client=_scope_client_label(scope),
                        method=method,
                        path=safe_path,
                        http_version=str(scope.get("http_version", "1.1")),
                        status=status_code,
                        duration_ms=duration_ms,
                    )
                    logger.info(line)
                slow = duration_ms > self._slow_request_ms
                large = response_bytes > self._large_response_bytes
                if slow or large:
                    _log.warning(
                        "runtime_request_slow",
                        method=method,
                        path=safe_path,
                        status=status_code,
                        duration_ms=duration_ms,
                        response_bytes=response_bytes,
                        slow=slow,
                        large_response=large,
                    )
            except Exception:
                pass
