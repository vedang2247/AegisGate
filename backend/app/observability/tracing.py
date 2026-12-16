import threading
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.trace import NonRecordingSpan, SpanContext, StatusCode, TraceFlags
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import TraceSpan


def _span_to_record(span: ReadableSpan) -> dict[str, Any]:
    ctx = span.get_span_context()
    start_ns = span.start_time or 0
    end_ns = span.end_time or start_ns
    started_at = datetime.fromtimestamp(start_ns / 1e9, tz=UTC)
    ended_at = datetime.fromtimestamp(end_ns / 1e9, tz=UTC)
    duration_ms = round(max(0.0, (end_ns - start_ns) / 1e6), 3)

    attrs: dict[str, Any] = {}
    if span.attributes:
        for k, v in span.attributes.items():
            attrs[k] = v if isinstance(v, (str, int, float, bool)) else str(v)

    status_name = "ERROR" if span.status.status_code == StatusCode.ERROR else "OK"

    return {
        "trace_id": f"{ctx.trace_id:032x}",
        "span_id": f"{ctx.span_id:016x}",
        "parent_span_id": f"{span.parent.span_id:016x}" if span.parent else None,
        "tenant_id": str(attrs.get("tenant_id", "unknown")),
        "name": span.name,
        "status": status_name,
        "attributes": attrs,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_ms": duration_ms,
    }


class PostgresSpanBufferProcessor(SpanProcessor):
    """OTel SpanProcessor buffering completed spans per trace_id for Postgres persistence."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spans_by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        return None

    def on_end(self, span: ReadableSpan) -> None:
        record = _span_to_record(span)
        with self._lock:
            self._spans_by_trace[record["trace_id"]].append(record)

    def pop_trace(self, trace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._spans_by_trace.pop(trace_id, [])

    def shutdown(self) -> None:
        with self._lock:
            self._spans_by_trace.clear()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


_span_processor = PostgresSpanBufferProcessor()
_provider = TracerProvider(resource=Resource.create({"service.name": "aegisgate"}))
_provider.add_span_processor(_span_processor)
_tracer = _provider.get_tracer("aegisgate")


def get_tracer() -> trace.Tracer:
    return _tracer


def new_trace_id() -> str:
    return uuid.uuid4().hex


@contextmanager
def trace_context(
    span_name: str,
    *,
    trace_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[tuple[trace.Span, str]]:
    """Start an OTel span, optionally anchored to an existing 32-hex trace_id."""
    parent_ctx = None
    if trace_id is not None and len(trace_id) == 32:
        try:
            trace_int = int(trace_id, 16)
            synthetic_parent = NonRecordingSpan(
                SpanContext(
                    trace_id=trace_int,
                    span_id=int(uuid.uuid4().hex[:16], 16),
                    is_remote=False,
                    trace_flags=TraceFlags(0x01),
                )
            )
            parent_ctx = trace.set_span_in_context(synthetic_parent)
        except ValueError:
            parent_ctx = None

    with _tracer.start_as_current_span(span_name, context=parent_ctx, attributes=attributes) as span:
        actual_trace_id = f"{span.get_span_context().trace_id:032x}"
        yield span, actual_trace_id


async def persist_trace_spans(
    session: AsyncSession,
    *,
    tenant_id: str,
    trace_id: str,
) -> int:
    """Persist all buffered OTel spans for trace_id into PostgreSQL trace_spans."""
    records = _span_processor.pop_trace(trace_id)
    if not records:
        return 0
    for rec in records:
        session.add(
            TraceSpan(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                trace_id=rec["trace_id"],
                span_id=rec["span_id"],
                parent_span_id=rec["parent_span_id"],
                name=rec["name"],
                status=rec["status"],
                attributes=rec["attributes"],
                started_at=rec["started_at"],
                ended_at=rec["ended_at"],
                duration_ms=rec["duration_ms"],
            )
        )
    await session.flush()
    return len(records)
