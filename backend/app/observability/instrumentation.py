"""Spans, metrics and log events for the agent's internal stages: a whole graph run, each
LangGraph node, each LLM call and each read-only SQL execution.

Only bounded metadata is recorded: names, providers, outcomes, counts, durations and
exception classes. Questions, prompts, SQL text, results and exception messages are not.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TypeVar

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from app.observability.metrics import (
    AGENT_DURATION, AGENT_RUNS, LLM_CALLS, LLM_DURATION, LLM_FALLBACKS, NODE_DURATION, NODE_ERRORS,
    SQL_DURATION, SQL_EXECUTIONS,
)

R = TypeVar("R")

logger = logging.getLogger("sql_agent")
tracer = trace.get_tracer("sql_agent")

# Response type -> agent run outcome.
_RESPONSE_OUTCOMES = {
    "sql": "success", "answer": "success", "clarification": "clarify", "refusal": "blocked", "error": "invalid",
}
# Values that may be copied from the graph state onto spans (anything else is dropped).
_KNOWN_INTENTS = {
    "generate_sql", "optimize_sql", "explain_sql", "debug_sql", "database_question", "clarify",
    "out_of_scope", "destructive", "blocked",
}
_KNOWN_REFUSALS = {"destructive", "prompt_injection", "too_long", "empty", "out_of_scope"}


def _span(name: str, **attributes: Any):
    # Exceptions are recorded by _mark_error, which keeps the class but not the message.
    return tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False,
    )


def _mark_error(span: Span, exc: BaseException) -> None:
    name = type(exc).__name__
    span.set_status(Status(StatusCode.ERROR, name))
    span.set_attribute("error.type", name)
    span.add_event("exception", {"exception.type": name})


def _seconds_since(start: float) -> float:
    return time.perf_counter() - start


# ------------------------------------------------------------------ agent run
class AgentRun:
    """Handle yielded by `agent_run`; call `complete(response)` once the graph has answered."""

    def __init__(self) -> None:
        self.outcome = "error"

    def complete(self, response: dict | None) -> None:
        self.outcome = _RESPONSE_OUTCOMES.get((response or {}).get("type"), "success")


@contextmanager
def agent_run(entrypoint: str) -> Iterator[AgentRun]:
    run = AgentRun()
    start = time.perf_counter()
    with _span("agent.run", **{"agent.entrypoint": entrypoint}) as span:
        logger.info("agent_run_started", extra={"entrypoint": entrypoint})
        error: BaseException | None = None
        try:
            yield run
        except (asyncio.CancelledError, GeneratorExit):  # client went away mid-stream
            run.outcome = "cancelled"
            raise
        except BaseException as exc:
            run.outcome, error = "error", exc
            _mark_error(span, exc)
            raise
        finally:
            elapsed = _seconds_since(start)
            span.set_attribute("agent.outcome", run.outcome)
            AGENT_RUNS.labels(run.outcome).inc()
            AGENT_DURATION.labels(run.outcome).observe(elapsed)
            fields = {"entrypoint": entrypoint, "outcome": run.outcome, "duration_ms": round(elapsed * 1000, 1)}
            if error is not None:
                logger.error("agent_run_failed", exc_info=error, extra=fields)
            else:
                logger.info("agent_run_completed", extra=fields)


# ---------------------------------------------------------------- graph nodes
def traced_node(name: str, fn: Callable) -> Callable:
    """Wrap a LangGraph node so each execution gets a span and latency/error metrics.
    The returned state update is passed through untouched; sync and async nodes both work."""
    NODE_DURATION.labels(name, "success")  # exists at zero before the node first runs
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def async_node(state, *args, **kwargs):
            with _node_span(name) as finish:
                return finish(await fn(state, *args, **kwargs))
        return async_node

    @functools.wraps(fn)
    def node(state, *args, **kwargs):
        with _node_span(name) as finish:
            return finish(fn(state, *args, **kwargs))
    return node


@contextmanager
def _node_span(name: str) -> Iterator[Callable[[Any], Any]]:
    start = time.perf_counter()
    with _span(f"agent.node.{name}", **{"agent.node.name": name}) as span:
        def finish(update: Any) -> Any:
            if isinstance(update, dict):
                _set_node_attributes(span, update)
            return update

        try:
            yield finish
        except Exception as exc:
            _mark_error(span, exc)
            span.set_attribute("agent.node.outcome", "error")
            NODE_ERRORS.labels(name, type(exc).__name__).inc()
            NODE_DURATION.labels(name, "error").observe(_seconds_since(start))
            raise
        span.set_attribute("agent.node.outcome", "success")
        NODE_DURATION.labels(name, "success").observe(_seconds_since(start))


def _set_node_attributes(span: Span, update: dict) -> None:
    if update.get("intent") in _KNOWN_INTENTS:
        span.set_attribute("agent.intent", update["intent"])
    if update.get("refusal_reason") in _KNOWN_REFUSALS:
        span.set_attribute("agent.refusal_reason", update["refusal_reason"])
    if isinstance(update.get("relevant_tables"), list):
        span.set_attribute("agent.schema.table_count", len(update["relevant_tables"]))
    validation = update.get("validation")
    if isinstance(validation, dict) and "valid" in validation:
        span.set_attribute("agent.validation.valid", bool(validation["valid"]))
    if isinstance(update.get("attempts"), int):
        span.set_attribute("agent.sql.attempt", update["attempts"])
    execution = update.get("execution")
    if isinstance(execution, dict):
        span.set_attribute("agent.execution.row_count", int(execution.get("row_count", 0)))
        span.set_attribute("agent.execution.truncated", bool(execution.get("truncated")))
        span.set_attribute("agent.execution.elapsed_ms", float(execution.get("elapsed_ms", 0.0)))
    if update.get("execution_error"):
        span.set_attribute("agent.execution.failed", True)


# ------------------------------------------------------------------ LLM calls
def observe_llm_call(
    call: Callable[[], R], *, provider: str, role: str, operation: str, fallback: bool = False
) -> R:
    start = time.perf_counter()
    attributes = {
        "gen_ai.system": provider, "gen_ai.operation.name": operation, "llm.model_role": role, "llm.fallback": fallback,
    }
    with _span(f"llm.{operation}", **attributes) as span:
        try:
            result = call()
        except Exception as exc:
            _mark_error(span, exc)
            _record_llm(span, provider, role, "error", start)
            raise
        _record_llm(span, provider, role, "success", start)
        return result


def _record_llm(span: Span, provider: str, role: str, outcome: str, start: float) -> None:
    span.set_attribute("llm.outcome", outcome)
    LLM_CALLS.labels(provider, role, outcome).inc()
    LLM_DURATION.labels(provider, role, outcome).observe(_seconds_since(start))


def record_llm_fallback(primary_provider: str, fallback_provider: str, exc: Exception) -> None:
    error_type = type(exc).__name__
    LLM_FALLBACKS.labels(primary_provider, fallback_provider).inc()
    trace.get_current_span().add_event("llm.fallback", {
        "llm.primary_provider": primary_provider, "llm.fallback_provider": fallback_provider, "error.type": error_type,
    })
    logger.warning("llm_fallback_activated", extra={
        "primary_provider": primary_provider, "fallback_provider": fallback_provider, "error_type": error_type,
    })


# ------------------------------------------------------------- SQL execution
class SQLExecution:
    """Handle yielded by `sql_execution`; set `elapsed_ms`, `row_count` and `truncated` on success."""

    elapsed_ms: float | None = None
    row_count: int = 0
    truncated: bool = False


@contextmanager
def sql_execution(*, timeout_errors: tuple[type[BaseException], ...] = ()) -> Iterator[SQLExecution]:
    start = time.perf_counter()
    record = SQLExecution()
    with _span("db.sqlite.execute", **{"db.system": "sqlite"}) as span:
        try:
            yield record
        except Exception as exc:
            outcome = "timeout" if isinstance(exc, timeout_errors) else "error"
            elapsed = _seconds_since(start)
            _mark_error(span, exc)
            span.set_attribute("db.outcome", outcome)
            SQL_EXECUTIONS.labels(outcome).inc()
            SQL_DURATION.labels(outcome).observe(elapsed)
            logger.warning("sql_execution_failed", extra={
                "outcome": outcome, "error_type": type(exc).__name__, "elapsed_ms": round(elapsed * 1000, 2),
            })
            raise
        # The executor already timed the query itself; reuse that measurement.
        elapsed = record.elapsed_ms / 1000 if record.elapsed_ms is not None else _seconds_since(start)
        span.set_attributes({
            "db.outcome": "success", "db.response.returned_rows": record.row_count,
            "db.result.truncated": record.truncated, "db.elapsed_ms": round(elapsed * 1000, 2),
        })
        SQL_EXECUTIONS.labels("success").inc()
        SQL_DURATION.labels("success").observe(elapsed)
        logger.info("sql_execution_completed", extra={
            "row_count": record.row_count, "truncated": record.truncated, "elapsed_ms": round(elapsed * 1000, 2),
        })
