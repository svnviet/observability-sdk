# svn-obskit

Lightweight instrumentation for services that report to
[observability-platform](https://github.com/svnviet/observability-platform). Only runtime dependency: `httpx`.

```bash
pip install svn-obskit                   # core
pip install "svn-obskit[otel,metrics]"   # + OpenTelemetry spans and Prometheus metrics
```

The distribution is `svn-obskit`; the Python package you import is `svn_obskit`. Python 3.11 or newer.

```python
from svn_obskit import Observability, WorkflowTracker

obs = Observability("video-generator").initialize()  # reads OBSKIT_* env vars
tracker = WorkflowTracker()

with tracker.workflow("news-video-pipeline", workflow_id="wf-123") as wf:
    with wf.step("video-render", attempt=1, max_attempts=3):  # async: `async with`
        render_video()
```

- Cross-service: add `ObservabilityMiddleware` to FastAPI; call other services with
  `integrations.httpx.client()/async_client()`; downstream code uses `tracker.current().step(...)`.
- Cross-process: `tracker.start_workflow / start_step / complete_step / fail_step`; `StepHandle.to_dict()`.
- Delivery never blocks or raises into business code. Events go to a bounded memory buffer, or to a SQLite
  outbox when `OBSKIT_OUTBOX_PATH` is set (survives crashes; at-least-once, the platform deduplicates).

| Variable | Meaning |
|---|---|
| `OBSKIT_PLATFORM_URL`, `OBSKIT_API_KEY` | where and how to deliver events |
| `OBSKIT_OUTBOX_PATH` | enables the durable outbox |
| `OBSKIT_ENVIRONMENT`, `OBSKIT_SERVICE_VERSION`, `OBSKIT_INSTANCE_ID` | identity |
| `OBSKIT_HEALTH_URL` | health route the platform should probe (sent at registration) |
| `OBSKIT_OTLP_ENDPOINT` (or `OTEL_EXPORTER_OTLP_ENDPOINT`), `OBSKIT_OTLP_HEADERS` (or `OTEL_EXPORTER_OTLP_HEADERS`) | span/log export target and its auth headers |
| `OBSKIT_OTLP_LOGS` (or `OTEL_LOGS_EXPORTER=otlp`) | also ship log records over OTLP |
| `OBSKIT_FLUSH_INTERVAL_S`, `OBSKIT_MAX_BACKOFF_S`, `OBSKIT_LOG_LEVEL` | tuning |

## Claude skill for agents

The package bundles a Claude Code skill that teaches an agent how to classify what a service does (service, worker,
job, workflow/step, logs, traces, metrics) and which SDK call reports it. Install it into a service repo with:

```bash
pip install svn-obskit && obskit init-claude      # or: python -m svn_obskit init-claude
```

It copies the skill to `.claude/skills/obs-integration/` and adds a marked block to `CLAUDE.md` (re-running updates it;
`--force` replaces the skill copy, `--user` installs into `~/.claude`, `--no-claude-md` skips `CLAUDE.md`). The skill
ships with the SDK, so it always matches the installed version.

## Spans and metrics (optional extras)

```bash
pip install "svn-obskit[otel,metrics]"
```

- **Tracing** (`[otel]`, `OBSKIT_OTLP_ENDPOINT=http://otel-collector:4318`): spans for requests, workflows, steps
  (one per attempt), worker jobs, outgoing calls (through `integrations.httpx`) and SQL (`integrations.sqlalchemy.instrument`).
  The trace id stored on a workflow run is the real trace id. `@span(...)` adds your own.
- **Logs over OTLP** (`[otel]`, `OTEL_LOGS_EXPORTER=otlp` or `OBSKIT_OTLP_LOGS=true`): log records also go to
  `<endpoint>/v1/logs`, each carrying the active trace/span ids (log ↔ trace links) and the job, workflow, step and worker ids
  as record attributes. Only per-process values (`service.name`, `service.instance.id`, `deployment.environment`, ...) are
  on the resource, so a log store indexes by service, instance and environment, never by request id. Off by default.
- **Auth and the standard variables**: `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<token>` (or `OBSKIT_OTLP_HEADERS`,
  which wins) is sent with every span and log export. `OTEL_EXPORTER_OTLP_ENDPOINT` is used when `OBSKIT_OTLP_ENDPOINT` is
  unset. The SDK sets `service.name` and `service.instance.id` itself (from the code and `OBSKIT_INSTANCE_ID`), so
  `OTEL_SERVICE_NAME` does not rename it; other `OTEL_RESOURCE_ATTRIBUTES` are added.
- **Metrics** (`[metrics]`): call `obs.mount_metrics(app)` for a Prometheus route at `/metrics`, or set
  `OBSKIT_METRICS_PORT` for processes without a web server. Covers process, HTTP, outgoing calls, database,
  exceptions, workers and workflows. Labels are bounded: only method, route template, status class, workflow name,
  step name, worker type and exception class; a label that produces over 100 values folds into `other`.
- Without the extras, or without an endpoint, both switch themselves off and everything else works unchanged.

## Workers, jobs and heartbeats

```python
worker = obs.worker("render-worker", worker_type="render", capacity=2)  # registers and heartbeats
with worker.job(job_id, workflow_run_id=run.id):  # async: `async with`
    render(job_id)
```

A heartbeat thread reports the service instance and every worker on `OBSKIT_HEARTBEAT_INTERVAL_S`,
independent of job execution. `obs.shutdown()` reports a planned stop, so only a crash looks like one.

## Registering, editing and removing

Registration is automatic: `initialize()` registers the service and this instance, `obs.worker(...)` registers a
worker. Set `OBSKIT_HEALTH_URL` to have the platform probe the instance. To correct or clean up **this process's own**
records afterwards:

```python
obs.registry.update_service(version="1.3.0", metadata={"team": "media"})
obs.registry.update_instance(metadata={"zone": "a"})  # merged; a key set to None is removed
obs.registry.set_health_url("https://video.example.com/health")
obs.registry.update_worker(worker, capacity=4)
obs.registry.remove_worker(worker)  # a worker that will not come back
obs.unregister()  # retire this instance for good (a normal stop is obs.shutdown())
```

Each call returns True/False and never raises. `obs.registry` is None when no platform URL is configured. A service's
name and environment are its identity and cannot be edited. Requires a platform with the edit/delete routes.

## Resilience (`svn_obskit.resilience`)

`Retry` / `RetryPolicy` (backoff, jitter, `run_step` records every attempt as a workflow step attempt),
`with_timeout` / `run_with_timeout` / `@timeout`, `CircuitBreaker` (CLOSED, OPEN, HALF_OPEN, state-change
callback), `Bulkhead`, and `IdempotencyGuard` with memory or SQLite stores. Each works in sync and async code.
Nothing here changes workflow state silently: retries show up as attempts.

## Built / not built

Built: OpenTelemetry spans, Prometheus metrics, SQLAlchemy instrumentation, identity, execution context (contextvars), W3C `traceparent` + correlation propagation, JSON logging
with redaction, workflow/step/attempt tracking, workers and heartbeats, resilience tools, transport (memory
buffer, SQLite outbox with dead letters, HTTP, background batching with backoff), FastAPI middleware, httpx
propagation.

Not built yet: RabbitMQ integration and transport, and a transactional outbox inside the application's own database.

## Releasing

A release is published to PyPI by [`.github/workflows/publish.yml`](.github/workflows/publish.yml) when a `v*` tag is
pushed. The workflow runs lint and the tests on Python 3.11 and 3.12, checks that the tag matches `version` in
`pyproject.toml`, builds the package, and publishes it with PyPI trusted publishing, so no API token is stored in
the repository. `.github/workflows/ci.yml` runs the same checks on every push and pull request.

One-time setup:

1. On PyPI, open <https://pypi.org/manage/account/publishing/> and add a **pending publisher**: project name
   `svn-obskit`, owner `svnviet`, repository `observability-sdk`, workflow `publish.yml`, environment `pypi`.
2. On GitHub, open the repository's Settings, Environments, and create an environment named `pypi`
   (optionally require your approval before each publish).

Each release:

```bash
# 1. bump `version` in pyproject.toml, commit and push to main
git tag -a v0.1.1 -m "svn-obskit 0.1.1" && git push origin v0.1.1
```

PyPI never accepts the same version twice, so a failed or wrong release needs a new version number.
