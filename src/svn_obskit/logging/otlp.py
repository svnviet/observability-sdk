"""Ship this process's log records to an OTLP/HTTP endpoint (`<endpoint>/v1/logs`), next to its spans.

Each record carries the active span's trace/span ids (so a log line links to its trace and back) and the
SDK's execution context (job, workflow, step, worker ids) as record attributes. Only per-process values live
on the resource. Like tracing, it degrades to a no-op when OpenTelemetry is not installed.
"""

import inspect
import logging
import time
from collections.abc import Mapping
from typing import Any

from svn_obskit.core.context import current_context
from svn_obskit.core.identity import ServiceIdentity
from svn_obskit.logging.formatter import _STANDARD, redact_text, redact_value

log = logging.getLogger("svn_obskit.logging.otlp")

try:
    from opentelemetry import trace

    try:  # opentelemetry-api >= 1.46 made the logs API public
        from opentelemetry.logs import LogRecord, SeverityNumber
    except ImportError:  # pragma: no cover - older opentelemetry-api
        from opentelemetry._logs import LogRecord, SeverityNumber
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

    try:  # opentelemetry-sdk >= 1.46 made the logs SDK public
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, LogRecordExporter
    except ImportError:  # pragma: no cover - older opentelemetry-sdk
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk._logs.export import LogExporter as LogRecordExporter

    _RECORD_PARAMS = set(inspect.signature(LogRecord.__init__).parameters)
    OTEL_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only without the optional extra
    OTEL_AVAILABLE = False

# Records from the export path itself would loop back into the exporter (an export error logs, which exports...).
_SKIPPED_LOGGERS = ("opentelemetry", "urllib3", "requests", "svn_obskit.logging.otlp")
# Per-request ids: record attributes (Loki structured metadata), never resource attributes or labels.
_CONTEXT_FIELDS = (
    "correlation_id", "workflow_id", "workflow_name", "workflow_run_id", "step_id", "step_attempt_id", "job_id",
    "worker_id",
)  # fmt: skip
_HANDLER_MARK = "_obskit_otlp_handler"


def _severity(levelno: int) -> "SeverityNumber":
    if levelno >= logging.CRITICAL:
        return SeverityNumber.FATAL
    if levelno >= logging.ERROR:
        return SeverityNumber.ERROR
    if levelno >= logging.WARNING:
        return SeverityNumber.WARN
    if levelno >= logging.INFO:
        return SeverityNumber.INFO
    return SeverityNumber.DEBUG


def _attribute_value(value: Any) -> Any:
    if isinstance(value, bool | int | float | str):
        return value
    return str(value)


class OtlpLogHandler(logging.Handler):
    """A logging handler that turns stdlib records into OTLP log records."""

    def __init__(self, provider: "LoggerProvider", level: int | str = logging.INFO) -> None:
        super().__init__(level)
        self._provider = provider
        setattr(self, _HANDLER_MARK, True)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(_SKIPPED_LOGGERS):
            return
        try:
            self._provider.get_logger(record.name).emit(self._translate(record))
        except Exception:  # never let telemetry break the caller, and never log from here (it would loop)
            pass

    def flush(self) -> None:
        try:
            self._provider.force_flush()
        except Exception:
            pass

    def _translate(self, record: logging.LogRecord) -> "LogRecord":
        ctx = current_context()
        attributes: dict[str, Any] = {"logger": record.name}
        for field in _CONTEXT_FIELDS:
            value = getattr(ctx, field)
            if value:
                attributes[field] = value
        for key, value in record.__dict__.items():
            if key not in _STANDARD and value is not None:
                attributes[key] = _attribute_value(redact_value(key, value))
        if record.exc_info and record.exc_info[0] is not None:
            attributes["exception.type"] = record.exc_info[0].__name__
            attributes["exception.message"] = redact_text(str(record.exc_info[1]))
            attributes["exception.stacktrace"] = redact_text(
                logging.Formatter().formatException(record.exc_info)
            )

        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid and ctx.trace_id:
            # No OTel span is active, but the SDK carries the caller's trace (from headers or a job): use it so
            # the line still links to that trace. Without a span id there is no valid span context to attach.
            if ctx.span_id:
                span_context = SpanContext(
                    trace_id=int(ctx.trace_id, 16), span_id=int(ctx.span_id, 16), is_remote=True,
                    trace_flags=TraceFlags(TraceFlags.SAMPLED),
                )  # fmt: skip
            else:
                attributes["trace_id"] = ctx.trace_id

        kwargs: dict[str, Any] = {
            "timestamp": int(record.created * 1e9),
            "observed_timestamp": time.time_ns(),
            "severity_text": record.levelname,
            "severity_number": _severity(record.levelno),
            "body": redact_text(record.getMessage()),
            "attributes": attributes,
        }
        if span_context.is_valid:
            if "context" in _RECORD_PARAMS:
                kwargs["context"] = trace.set_span_in_context(NonRecordingSpan(span_context))
            else:  # pragma: no cover - opentelemetry-api before LogRecord took a context
                kwargs.update(
                    trace_id=span_context.trace_id, span_id=span_context.span_id,
                    trace_flags=span_context.trace_flags,
                )  # fmt: skip
        return LogRecord(**kwargs)


class OtlpLogs:
    """Owns this process's LoggerProvider and the root-logger handler that feeds it."""

    def __init__(self, provider: "LoggerProvider", handler: OtlpLogHandler) -> None:
        self._provider = provider
        self.handler = handler

    @classmethod
    def configure(
        cls,
        identity: ServiceIdentity,
        *,
        endpoint: str | None = None,
        headers: Mapping[str, str] | None = None,
        exporter: "LogRecordExporter | None" = None,
        level: str = "INFO",
    ) -> "OtlpLogs | None":
        """Install the handler on the root logger, or return None when OTel is missing or nothing would receive logs.

        `headers` are sent with every export; without them the exporter reads OTEL_EXPORTER_OTLP_HEADERS /
        OTEL_EXPORTER_OTLP_LOGS_HEADERS. `exporter` lets tests receive records without an endpoint.
        """
        if not OTEL_AVAILABLE:
            if endpoint:
                log.warning(
                    "OTLP log export is on but opentelemetry is not installed; install svn-obskit[otel]"
                )
            return None
        if not (endpoint or exporter):
            return None
        from svn_obskit.tracing.provider import build_resource

        provider = LoggerProvider(resource=build_resource(identity))
        if exporter is not None:
            provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        if endpoint:
            try:
                from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
            except ImportError:  # pragma: no cover - older exporter package
                from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

            url = endpoint.rstrip("/") + "/v1/logs"
            otlp = OTLPLogExporter(endpoint=url, headers=dict(headers) if headers else None, timeout=5)
            provider.add_log_record_processor(BatchLogRecordProcessor(otlp))
        root = logging.getLogger()
        for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
            root.removeHandler(old)
        handler = OtlpLogHandler(provider, level.upper())
        root.addHandler(handler)
        return cls(provider, handler)

    def flush(self, timeout_ms: int = 5000) -> bool:
        try:
            return bool(self._provider.force_flush(timeout_ms))
        except Exception:
            return False

    def shutdown(self) -> None:
        logging.getLogger().removeHandler(self.handler)
        try:
            self._provider.shutdown()  # flushes records still waiting in the exporter
        except Exception:
            log.debug("logger provider shutdown failed", exc_info=True)


__all__ = ["OtlpLogHandler", "OtlpLogs"]
