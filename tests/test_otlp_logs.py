import logging

import pytest

try:
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
except ImportError:  # opentelemetry-sdk < 1.46
    from opentelemetry.sdk._logs.export import InMemoryLogExporter as InMemoryLogRecordExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from svn_obskit import Observability, use_context
from svn_obskit.core.config import ObservabilityConfig, parse_headers

log = logging.getLogger("app.render")


@pytest.fixture
def obs():
    spans, records = InMemorySpanExporter(), InMemoryLogRecordExporter()
    o = Observability(
        "svc-logs", span_processor=SimpleSpanProcessor(spans), log_exporter=records, environment="test",
        heartbeat_interval_s=3600,
    ).initialize()  # fmt: skip
    o.spans, o.records = spans, records

    def finished():
        o.logs.flush()
        return [r.log_record if hasattr(r, "log_record") else r for r in records.get_finished_logs()]

    o.finished = finished
    yield o
    o.shutdown()


def test_log_inside_a_job_carries_its_trace_and_ids_but_not_on_the_resource(obs):
    worker = obs.worker("renderer", worker_type="render")
    with use_context(workflow_id="wf-1", workflow_run_id="run-1", step_id="step-1"):
        with worker.job("job-7"):
            log.warning("frame %s dropped", 12, extra={"frame": 12})
    (record,) = [r for r in obs.finished() if r.body == "frame 12 dropped"]
    (span,) = [s for s in obs.spans.get_finished_spans() if s.name == "job render"]
    assert record.trace_id == span.context.trace_id and record.span_id == span.context.span_id
    assert record.severity_text == "WARNING" and record.severity_number.name == "WARN"
    attrs = dict(record.attributes)
    assert attrs["job_id"] == "job-7" and attrs["worker_id"] == "renderer" and attrs["frame"] == 12
    assert (attrs["workflow_id"], attrs["workflow_run_id"], attrs["step_id"]) == ("wf-1", "run-1", "step-1")
    resource = dict(obs.logs._provider.resource.attributes)
    assert resource["service.name"] == "svc-logs" and resource["deployment.environment"] == "test"
    assert resource["service.instance.id"]
    assert not {"job_id", "workflow_id", "trace_id"} & set(resource)


def test_a_caller_trace_from_headers_links_logs_without_a_local_span(obs):
    trace_id, span_id = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    with use_context(trace_id=trace_id, span_id=span_id):
        log.info("accepted")
    (record,) = [r for r in obs.finished() if r.body == "accepted"]
    assert f"{record.trace_id:032x}" == trace_id and f"{record.span_id:016x}" == span_id


def test_secrets_are_redacted_and_exceptions_described(obs):
    try:
        raise RuntimeError("upstream said token=abc123")
    except RuntimeError:
        log.exception("call failed with Bearer abc.def", extra={"api_key": "k-1"})
    (record,) = [r for r in obs.finished() if r.body.startswith("call failed")]
    attrs = dict(record.attributes)
    assert "abc.def" not in record.body and attrs["api_key"] == "[REDACTED]"
    assert attrs["exception.type"] == "RuntimeError" and "abc123" not in attrs["exception.message"]


def test_the_exporters_own_logs_are_not_fed_back(obs):
    logging.getLogger("opentelemetry.exporter.otlp").warning("export failed")
    logging.getLogger("urllib3.connectionpool").warning("retrying")
    assert not [r for r in obs.finished() if r.body in ("export failed", "retrying")]


def test_shutdown_removes_the_handler(obs):
    handler = obs.logs.handler
    obs.shutdown()
    assert handler not in logging.getLogger().handlers


def test_log_export_is_off_unless_asked(monkeypatch):
    for var in (
        "OBSKIT_OTLP_LOGS",
        "OTEL_LOGS_EXPORTER",
        "OBSKIT_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OBSKIT_OTLP_ENDPOINT", "http://collector:4318")
    assert ObservabilityConfig.from_env("s").otlp_logs is False
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "otlp")
    assert ObservabilityConfig.from_env("s").otlp_logs is True
    monkeypatch.setenv("OBSKIT_OTLP_LOGS", "false")  # the SDK's own switch wins
    assert ObservabilityConfig.from_env("s").otlp_logs is False


def test_the_standard_otel_endpoint_is_the_fallback(monkeypatch):
    monkeypatch.delenv("OBSKIT_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://hub.example")
    assert ObservabilityConfig.from_env("s").otlp_endpoint == "https://hub.example"
    monkeypatch.setenv("OBSKIT_OTLP_ENDPOINT", "http://collector:4318")
    assert ObservabilityConfig.from_env("s").otlp_endpoint == "http://collector:4318"


def test_headers_parse_like_otel():
    assert parse_headers("Authorization=Bearer%20abc, X-Org = 7") == {
        "authorization": "Bearer abc",
        "x-org": "7",
    }
    assert parse_headers("Authorization=Bearer abc") == {"authorization": "Bearer abc"}
    assert parse_headers("") is None and parse_headers("junk") is None
