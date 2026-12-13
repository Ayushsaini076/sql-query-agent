"""Prometheus metrics. Labels are restricted to small, fixed value sets (route templates,
node names, providers, outcomes, exception classes): never ids, user input or SQL."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest

# Different stages run on very different time scales, so each gets its own buckets.
_HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120)
_NODE_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
_LLM_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)
_SQL_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)

HTTP_REQUESTS = Counter(
    "sql_agent_http_requests_total", "HTTP requests handled.", ["method", "route", "status_code"],
)
HTTP_DURATION = Histogram(
    "sql_agent_http_request_duration_seconds", "End-to-end HTTP request latency (including streamed bodies).",
    ["method", "route"], buckets=_HTTP_BUCKETS,
)
AGENT_RUNS = Counter(
    "sql_agent_agent_runs_total",
    "Agent graph runs by outcome (success, blocked, clarify, invalid, error, cancelled).", ["outcome"],
)
AGENT_DURATION = Histogram(
    "sql_agent_agent_run_duration_seconds", "Agent graph run latency.", ["outcome"], buckets=_HTTP_BUCKETS,
)
NODE_DURATION = Histogram(
    "sql_agent_node_duration_seconds", "LangGraph node latency.", ["node", "outcome"], buckets=_NODE_BUCKETS,
)
NODE_ERRORS = Counter(
    "sql_agent_node_errors_total", "LangGraph nodes that raised.", ["node", "error_type"],
)
LLM_CALLS = Counter(
    "sql_agent_llm_calls_total", "LLM calls by provider, model role and outcome.",
    ["provider", "model_role", "outcome"],
)
LLM_DURATION = Histogram(
    "sql_agent_llm_call_duration_seconds", "LLM call latency.", ["provider", "model_role", "outcome"],
    buckets=_LLM_BUCKETS,
)
LLM_FALLBACKS = Counter(
    "sql_agent_llm_fallback_total", "Calls retried on the fallback provider after the primary failed.",
    ["primary_provider", "fallback_provider"],
)
SQL_EXECUTIONS = Counter(
    "sql_agent_sql_executions_total", "Read-only SQL executions by outcome (success, error, timeout).", ["outcome"],
)
SQL_DURATION = Histogram(
    "sql_agent_sql_execution_duration_seconds", "Read-only SQL execution latency.", ["outcome"],
    buckets=_SQL_BUCKETS,
)


# Create the known label values at zero, so a counter's first increment is visible to
# increase()/rate(); a series that is born at 1 has no earlier sample to compare against.
for _outcome in ("success", "blocked", "clarify", "invalid", "error", "cancelled"):
    AGENT_RUNS.labels(_outcome)
    AGENT_DURATION.labels(_outcome)
for _outcome in ("success", "error", "timeout"):
    SQL_EXECUTIONS.labels(_outcome)
    SQL_DURATION.labels(_outcome)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
