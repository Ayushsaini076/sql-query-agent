# Observability

The SQL agent emits three correlated signals: structured logs, metrics and traces. Every request gets an `X-Request-ID` and an OpenTelemetry trace id, and both appear on every log line. A slow or failing request can be followed from its HTTP response to its log lines to the exact stage that caused it.

The stack runs **locally only**: native binaries via `observability/run-local.sh`, or `docker compose up`. The Render deployment ships just the app. Its JSON logs appear in Render's log viewer, `/metrics` is served, and traces are created but not exported, because no OTLP endpoint is set there.

## Architecture

```mermaid
flowchart LR
    client([Browser / curl]) -->|HTTP :8000| mw

    subgraph api [SQL Query Agent · FastAPI]
        direction TB
        mw["Request middleware<br/>X-Request-ID · HTTP metrics · request logs"]
        nodes["LangGraph nodes<br/>agent.node.* spans"]
        llmcalls["LLM calls<br/>llm.* spans"]
        sqlite[("SQLite<br/>db.sqlite.execute")]
        mw --> nodes --> llmcalls
        nodes --> sqlite
    end

    api -->|JSON lines to LOG_FILE| logfile[["observability/logs/sql-agent.log"]]
    logfile -->|tail| alloy["Grafana Alloy :12345"]
    alloy -->|push| loki[("Loki :3100")]
    prom[("Prometheus :9090")] -->|scrape /metrics every 5 s| api
    api -->|OTLP/HTTP :4318| jaeger[("Jaeger :16686")]

    grafana["Grafana :3000"] --> prom
    grafana --> loki
    grafana --> jaeger
    loki -.->|trace_id link| jaeger
```

| Signal | Produced by the app | Collected by | Stored in | Viewed in |
|---|---|---|---|---|
| Logs | One JSON object per line on stdout, plus `LOG_FILE` when set | **Alloy** tails the file | **Loki** (labels `level`, `service_name`; `request_id`/`trace_id` as structured metadata) | Grafana |
| Metrics | `GET /metrics` (Prometheus exposition) | **Prometheus** scrapes every 5 s | Prometheus TSDB | Grafana, Prometheus UI |
| Traces | OTLP/HTTP spans when `OTEL_EXPORTER_OTLP_ENDPOINT` is set | sent directly to **Jaeger** | Jaeger (in-memory) | Jaeger UI, Grafana (trace-by-id) |

The three signals are joined by two ids:

- **`request_id`** (the `X-Request-ID` header) is what a client or user sees. Use it to find a request's log lines.
- **`trace_id`** is on every log line and every span. Use it to jump from a log line to the request's span waterfall.

Grafana's Loki datasource turns `trace_id` into links: **Open trace in Jaeger** (inside Grafana) and **Open in Jaeger UI**. Jaeger spans link back to their logs.

### Trace structure

A successful `/ask` produces this trace (the same shape applies to `/api/chat` and `/api/chat/stream`):

```
client ──► FastAPI ──► RequestObservabilityMiddleware (request id, HTTP metrics, request logs)
              │
              └─ POST /ask  [server span]
                 └── agent.run
                     ├── agent.node.guard_input
                     ├── agent.node.classify_intent ── llm.structured_output
                     ├── agent.node.retrieve_schema
                     ├── agent.node.generate_sql ───── llm.structured_output
                     ├── agent.node.validate_sql
                     ├── agent.node.analyze_sql
                     ├── agent.node.execute_sql ────── db.sqlite.execute
                     ├── agent.node.generate_explanation ── llm.chat
                     └── agent.node.respond
```

Only nodes that actually ran produce spans. A refused, clarified or self-corrected request shows its real path.

## The Grafana dashboard

**SQL Query Agent** (`observability/grafana/dashboards/sql-query-agent.json`) puts everything on one page:

- **Service health:** tiles for up/down, agent runs, agent success rate, 5xx ratio, agent p95 and LLM fallbacks.
- **Traffic:** requests and p95 latency by route, and responses by status code.
- **Agent pipeline:** runs by outcome, *where the time goes* (p95 per LangGraph node), a latency heatmap and a node-errors table.
- **LLM:** calls, p95 latency and fallbacks.
- **Database:** SQL executions and their p95 latency.
- **Recent requests:** one row per request. Its trace_id opens the span waterfall, and its request_id loads the drill-down below.
- **Logs:** volume by level, warnings and errors, and a drill-down by request ID.

Variables at the top: Route, Log level and Request ID. Agent failures are marked as red annotations on every time series.

> **Grafana + Jaeger 2.2x:** Jaeger now serves service listing and trace search only on its `/api/v3` API. Grafana's Jaeger datasource uses the older endpoints unless the `jaegerEnableGrpcEndpoint` feature toggle is on. Without the toggle, "Save & test" fails and Jaeger panels show no services. Even with the toggle, Grafana 12.3 still searches traces through the old `/api/traces?service=` endpoint, which Jaeger 2.23 answers with 404. So the dashboard lists recent requests from Loki (`http_request_completed`) and links each one to its trace by ID, which works. `docker-compose.yml` enables the toggle. For a Grafana you run yourself, add the following to `/etc/grafana/grafana.ini` and restart Grafana:
>
> ```ini
> [feature_toggles]
> jaegerEnableGrpcEndpoint = true
> ```

## Design decisions

**Instrument the existing workflow, don't wrap it in a new one.** Spans come from a wrapper applied when the graph is built (`traced_node` in `graph.py`). Routing and node logic are unchanged, and a node that didn't run produces no span.

**Pure ASGI middleware.** `RequestObservabilityMiddleware` is plain ASGI rather than `BaseHTTPMiddleware`. SSE responses stream through unbuffered, and the request's `ContextVar`s stay visible to the handler. The FastAPI OpenTelemetry instrumentation wraps it, so request logs already carry the server span's `trace_id`.

**`ContextVar` for the request id.** It follows the request through `async` code and into the worker threads where LangGraph runs synchronous nodes, because those threads copy the context. Concurrent requests never see each other's id, which a test covers.

**Bounded metric labels.** Labels are route *templates*, node names, providers, outcomes and exception classes. Per-request ids live only in logs and traces, where high cardinality is cheap. Known label values are created at zero on startup, so a counter's first increment is visible to `increase()`.

**No payloads in telemetry.** Prompts, questions, SQL, result rows and exception *messages* are never logged or attached to spans; only exception classes are. Provider errors can echo request content, so even the LLM fallback warning records only the error type.

**Logs via a file and Alloy, traces direct to Jaeger.** The app writes JSON to stdout, which Render keeps, and optionally to a rotating file that Alloy tails. Logging never blocks on the network, and Loki being down loses nothing, because Alloy catches up from the file. Traces go straight to Jaeger's OTLP port with no collector hop. Export runs in a background thread, so an unreachable Jaeger only costs dropped spans, never failed requests.

**Telemetry is optional at runtime.** `OBSERVABILITY_ENABLED=false` turns it all off. With no OTLP endpoint, spans are still created (so logs keep their trace ids) but not exported. That's why the same image runs unchanged on Render.

## Code

| File | Responsibility |
|---|---|
| `backend/app/observability/context.py` | Request id `ContextVar`; validates the incoming `X-Request-ID` (8–64 chars of `[A-Za-z0-9._-]`), otherwise generates a UUID |
| `backend/app/observability/logging.py` | JSON formatter (`timestamp, level, logger, message, service, request_id, trace_id, span_id`, extra fields) |
| `backend/app/observability/metrics.py` | Prometheus metric definitions |
| `backend/app/observability/tracing.py` | Tracer provider, OTLP exporter, FastAPI instrumentation |
| `backend/app/observability/middleware.py` | Pure-ASGI middleware: request id header, HTTP metrics, `http_request_*` logs |
| `backend/app/observability/instrumentation.py` | `agent_run`, `traced_node`, `observe_llm_call`, `sql_execution`: spans, metrics and log events for the internal stages |

Integration points: `graph.py` wraps every node with `traced_node`, `llm.py` instruments structured and chat calls and the fallback, `executor.py` wraps `execute()`, and `main.py` wires it all up and adds `/ask`, `/health` and `/metrics`.

## Endpoints

| Endpoint | Purpose |
|---|---|
| `POST /ask` `{"question": "..."}` | One-shot question through the same graph as `/api/chat`. Returns `{request_id, trace_id, response}`. Each call uses its own thread id, which is deleted afterwards. Empty, whitespace-only or longer than 4000 characters → 422 before the graph runs. |
| `GET /health` | `{"status": "ok" \| "degraded", "llm_ready": bool}`, with 503 when degraded. `/api/health` is unchanged (Render uses it). |
| `GET /metrics` | Prometheus exposition. Not counted in its own metrics, not logged, not traced. |

## Metrics

| Metric | Type | Labels |
|---|---|---|
| `sql_agent_http_requests_total` | counter | `method`, `route` (template), `status_code` |
| `sql_agent_http_request_duration_seconds` | histogram | `method`, `route` |
| `sql_agent_agent_runs_total` / `_agent_run_duration_seconds` | counter / histogram | `outcome`: success, blocked, clarify, invalid, error, cancelled |
| `sql_agent_node_duration_seconds` | histogram | `node`, `outcome` |
| `sql_agent_node_errors_total` | counter | `node`, `error_type` (exception class) |
| `sql_agent_llm_calls_total` / `_llm_call_duration_seconds` | counter / histogram | `provider`, `model_role` (main/fast), `outcome` |
| `sql_agent_llm_fallback_total` | counter | `primary_provider`, `fallback_provider` |
| `sql_agent_sql_executions_total` / `_sql_execution_duration_seconds` | counter / histogram | `outcome`: success, error, timeout |

Labels are bounded by design: no request or session ids, user text, SQL, raw paths or exception messages.

## What is never recorded

Prompts, questions, conversation history, SQL text, result rows, API keys and exception *messages* are kept out of logs and spans. Exceptions are reduced to their class (plus stack frames in logs), because provider errors can echo request content. Loki labels are only `level`, `service_name`, `job` and `filename`. `request_id` and `trace_id` are Loki *structured metadata*: filterable without creating a stream per request.

## Configuration

| Variable | Default | |
|---|---|---|
| `OBSERVABILITY_ENABLED` | `true` | Turns off the middleware, `/metrics` and tracing setup |
| `SERVICE_NAME` | `sql-query-agent` | `service.name` on traces, `service` in logs |
| `LOG_LEVEL` | `INFO` | |
| `LOG_FILE` | unset | Also write JSON logs to this file (rotated at 10 MB × 3) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | OTLP/HTTP base URL, e.g. `http://localhost:4318`. Unset: spans are still created (so logs carry trace ids) but not exported. |
| `OTEL_CONSOLE_EXPORT` | `false` | Print spans to stdout (debugging) |

An unreachable collector never fails requests. Exports run in a background thread and only log a warning.

## Running the stack

### Option 1: local binaries (Loki, Alloy, Prometheus) + Jaeger

`observability/run-local.sh` starts the binaries named by `LOKI_BIN`, `ALLOY_BIN`, `PROMETHEUS_BIN` and `JAEGER_BIN` (or found on `PATH`). Set them in `observability/.env.local` (git-ignored). Without a Jaeger binary, the script runs Jaeger in Docker if Docker is usable.

```bash
observability/run-local.sh start     # Loki :3100, Alloy :12345, Prometheus :9090, Jaeger :16686/:4318

cd backend
LOG_FILE=../observability/logs/sql-agent.log OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
  .venv/bin/uvicorn app.main:app --port 8000 --no-access-log

# Once: add the Prometheus/Loki/Jaeger datasources and the dashboard to your running Grafana
GRAFANA_AUTH=admin:<password> python3 observability/grafana/provision.py

observability/run-local.sh status
observability/run-local.sh stop
```

Jaeger v2 is a single binary: download `jaeger-<version>-linux-amd64.tar.gz` from the Jaeger GitHub releases page and set `JAEGER_BIN`. Its defaults are UI :16686 and OTLP :4317/:4318.

### Option 2: Docker Compose

```bash
docker compose up --build
```

This brings up the app, Jaeger, Prometheus, Loki, Alloy and Grafana. Grafana is at http://localhost:3001 (admin/admin), with the datasources and the **SQL Query Agent** dashboard provisioned. Ports 3100, 9090, 12345, 16686 and 4318 are shared with option 1, so run one option or the other.

## Demo scenarios

**A. Successful business action** (a read-only SQL query):

```bash
curl -i -X POST http://localhost:8000/ask -H "Content-Type: application/json" \
  -H "X-Request-ID: demo-success-0001" -d '{"question":"How many customers are there?"}'
```

1. The response carries `X-Request-ID: demo-success-0001` and a `trace_id` in the body.
2. Logs, in Grafana Explore → Loki: `{service_name="sql-query-agent"} | request_id="demo-success-0001"`. Expect `http_request_started → agent_run_started → sql_execution_completed → agent_run_completed → http_request_completed`.
3. Metrics, in Prometheus: `sql_agent_http_requests_total{route="/ask"}` and `histogram_quantile(0.95, sum by (le) (rate(sql_agent_http_request_duration_seconds_bucket{route="/ask"}[5m])))`.
4. Trace: paste the `trace_id` into Jaeger, or click **Open trace in Jaeger** on a log line. Node spans, LLM spans and `db.sqlite.execute` show where the time went.

**B. Invalid request:**

```bash
curl -i -X POST http://localhost:8000/ask -H "Content-Type: application/json" \
  -H "X-Request-ID: demo-invalid-0001" -d '{"question":""}'
```

The response is 422 with the same `X-Request-ID`. The `http_request_completed` log line is at `warning` level with `status_code: 422`. `sql_agent_http_requests_total{route="/ask",status_code="422"}` goes up and no `agent_run_*` events appear: validation stopped the input before the agent ran.

**C. Controlled failure** (test only; no failure endpoint exists in the app).
`tests/test_observability_api.py::test_llm_failure_is_visible_in_response_logs_metrics_and_trace` injects a fake LLM whose router call raises `TimeoutError`. It asserts on four kinds of evidence:

- the client gets a sanitized 502 ("took too long");
- `agent_run_failed` is logged with `exception_type: TimeoutError` and no message text;
- `sql_agent_agent_runs_total{outcome="error"}` and `sql_agent_node_errors_total{node="classify_intent",error_type="TimeoutError"}` go up;
- the error spans run `llm.structured_output → agent.node.classify_intent → agent.run`, which names the failing stage.

## Debugging story (controlled, injected for the demo)

1. The dashboard's **HTTP latency p95** for `/ask` rises.
2. **Node latency p95** shows the time is in `classify_intent`, not in `execute_sql`.
3. A slow request's `X-Request-ID` finds its log lines in Loki, and the log line links to the trace.
4. In the trace, the `llm.structured_output` child of `agent.node.classify_intent` spans nearly the whole node, with `gen_ai.system` naming the provider. The delay is LLM inference, not SQL (`db.sqlite.execute` takes under a millisecond).
5. `sql_agent_llm_call_duration_seconds` by provider shows whether it's recurring. `sql_agent_llm_fallback_total` shows whether the fallback provider is absorbing failures.
6. Fix at the right layer: `LLM_TIMEOUT_S`, a faster `LLM_FAST_MODEL` for routing, or `LLM_FALLBACK_PROVIDER`.

## Tradeoff: detail vs. overhead and exposure

Every span, log line and series costs CPU, memory and storage. Payloads (prompts, SQL, rows) would make debugging easier but would turn the telemetry stores into copies of user data. High-cardinality labels such as request ids would make Prometheus expensive. So the app records bounded metadata (names, outcomes, counts, durations, exception classes) as counters and histograms, keeps per-request ids in logs and traces only, and leaves payloads out. Every trace is recorded, which is fine for a demo. At real traffic, add head sampling (`OTEL_TRACES_SAMPLER=parentbased_traceidratio`) or tail sampling in a collector.

## AI assistant access (MCP)

Claude Code (or any MCP client) can query the stack directly. That covers questions like "which node is slowest today?" or "pull the logs and trace for request X".

| MCP server | Gives the assistant | Setup |
|---|---|---|
| **Grafana** ([`mcp-grafana`](https://github.com/grafana/mcp-grafana)) | PromQL and LogQL through Grafana's datasources, dashboards, panel queries | Download the release binary; create a Grafana service account with the **Viewer** role and a token |
| **Jaeger** (built into Jaeger 2.2x) | Trace search, critical path, error spans, span details | Nothing to install: `http://localhost:16686/api/ai/mcp/` |

```bash
claude mcp add grafana \
  -e GRAFANA_URL=http://localhost:3000 -e GRAFANA_SERVICE_ACCOUNT_TOKEN=<token> \
  -- /path/to/mcp-grafana --disable-write          # read-only
claude mcp add --transport http jaeger http://localhost:16686/api/ai/mcp/
```

Both use `local` scope by default (this project, your machine), so the token is never written to the repository. `mcp-grafana`'s trace tools target Grafana Tempo, which is why traces come from Jaeger's own MCP server.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| App logs `Transient error … localhost:4318 … Connection refused` | Jaeger isn't running. Requests are unaffected; spans are dropped. Run `observability/run-local.sh status`, then `start`. |
| Stack components disappear after a while | Something killed their process group. `run-local.sh` starts each one with `setsid`; start it from your own terminal, not from a tool that cleans up its children. |
| Loki `/ready` keeps saying `Ingester not ready: waiting for 15s after being ready` | Cosmetic. Check that queries work: `curl -G localhost:3100/loki/api/v1/labels`. |
| `http://localhost:8000/` returns `{"detail":"Not Found"}` | The UI isn't built into `backend/static`. Use the Vite dev server (`cd frontend && npm run dev`, then :5173), or `/docs` for the API. |
| Grafana Jaeger datasource "Save & test" fails, or Jaeger panels are empty | Jaeger 2.2x serves search only on `/api/v3`. Enable `jaegerEnableGrpcEndpoint` (see above). Trace search inside Grafana still won't work; use the Recent requests table or the Jaeger UI. |
| `provision.py` creates the folder but no dashboard (409 `already exists`) | Fixed: in Grafana 12, folders and dashboards share one uid namespace. Re-running the current script removes the empty folder left by the old version. |
| "Agent runs" stays at 0 after one request | A counter's first sample has nothing to compare against. Fixed by creating label values at zero on startup; restart the app once after upgrading. |
