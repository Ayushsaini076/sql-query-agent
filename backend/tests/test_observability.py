"""Unit tests for the observability layer: request ids, JSON logs, node/LLM/SQL spans and metrics."""

import asyncio
import json
import logging
import sys

import httpx
import pytest
from langchain_core.messages import HumanMessage
from opentelemetry.trace import StatusCode
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.agent.llm import FallbackLLM, chat_call, structured_call
from app.agent.models import SQLDraft
from app.db.executor import QueryTimeout
from app.observability.context import get_request_id, resolve_request_id
from app.observability.instrumentation import traced_node
from app.observability.logging import JsonFormatter
from app.observability.middleware import RequestObservabilityMiddleware
from tests.conftest import metric
from tests.fakes import ScriptedLLM

INFINITE = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT COUNT(*) FROM n"


# ---------------------------------------------------------------- request ids
@pytest.mark.parametrize("incoming", [None, "", "short", "x" * 65, "bad id with spaces", "id\n{\"inject\": 1}"])
def test_invalid_or_missing_request_id_is_replaced(incoming):
    rid = resolve_request_id(incoming)
    assert rid != incoming and len(rid) == 32


def test_valid_request_id_is_kept():
    assert resolve_request_id("client-req_0001.a") == "client-req_0001.a"


async def _echo_request_id(request):
    await asyncio.sleep(0.01)  # let concurrent requests interleave
    return JSONResponse({"seen": get_request_id()})


def test_concurrent_requests_keep_their_own_request_id():
    app = RequestObservabilityMiddleware(Starlette(routes=[Route("/echo", _echo_request_id)]))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            ids = [f"request-{i:04d}" for i in range(20)]
            responses = await asyncio.gather(*(client.get("/echo", headers={"X-Request-ID": i}) for i in ids))
            return ids, responses

    ids, responses = asyncio.run(run())
    for rid, response in zip(ids, responses):
        assert response.headers["X-Request-ID"] == rid
        assert response.json()["seen"] == rid
    assert get_request_id() is None  # reset after each request


# ---------------------------------------------------------------- JSON logs
def test_json_formatter_fields_and_exception_without_message():
    secret = "-".join(["secret", "api", "key", "123"])  # built at runtime, so it is not in the source line
    try:
        raise ValueError(f"{secret} SELECT * FROM Customers")
    except ValueError:
        record = logging.getLogger("sql_agent").makeRecord(
            "sql_agent", logging.ERROR, __file__, 1, "agent_run_failed", (), sys.exc_info(), extra={"outcome": "error"},
        )
    entry = json.loads(JsonFormatter("svc").format(record))
    assert entry["message"] == "agent_run_failed" and entry["level"] == "error" and entry["service"] == "svc"
    assert entry["outcome"] == "error" and entry["exception_type"] == "ValueError"
    assert entry["timestamp"].endswith("+00:00")
    assert secret not in json.dumps(entry)  # exception text is never logged
    assert "stack" in entry


# ---------------------------------------------------------------- node spans
def test_traced_node_records_span_attributes_and_metrics(spans):
    before = metric("sql_agent_node_duration_seconds_count", node="execute_sql", outcome="success")
    update = {"execution": {"row_count": 8, "truncated": False, "elapsed_ms": 1.5}, "intent": "generate_sql"}
    node = traced_node("execute_sql", lambda state: update)
    assert node({}) is update  # state update passed through untouched
    (span,) = spans.get_finished_spans()
    assert span.name == "agent.node.execute_sql"
    assert span.attributes["agent.execution.row_count"] == 8
    assert span.attributes["agent.intent"] == "generate_sql"
    assert span.attributes["agent.node.outcome"] == "success"
    assert metric("sql_agent_node_duration_seconds_count", node="execute_sql", outcome="success") == before + 1


def test_traced_node_marks_errors_and_reraises(spans):
    before = metric("sql_agent_node_errors_total", node="generate_sql", error_type="TimeoutError")

    def boom(state):
        raise TimeoutError("provider timed out for question: what is my salary?")

    with pytest.raises(TimeoutError):
        traced_node("generate_sql", boom)({})
    (span,) = spans.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["error.type"] == "TimeoutError"
    assert "salary" not in str(span.events[0].attributes)  # message not recorded
    assert metric("sql_agent_node_errors_total", node="generate_sql", error_type="TimeoutError") == before + 1


def test_traced_node_supports_async_nodes(spans):
    async def node(state):
        return {"attempts": 2}

    wrapped = traced_node("validate_sql", node)
    assert asyncio.iscoroutinefunction(wrapped)
    assert asyncio.run(wrapped({})) == {"attempts": 2}
    assert spans.get_finished_spans()[0].attributes["agent.sql.attempt"] == 2


def test_unknown_state_values_are_not_copied_to_spans(spans):
    traced_node("classify_intent", lambda s: {"intent": "free text from a model"})({})
    assert "agent.intent" not in spans.get_finished_spans()[0].attributes


# ---------------------------------------------------------------- LLM spans
def _draft():
    return SQLDraft(sql="SELECT 1", assumptions=[], unanswerable_reason=None)


class _FailingLLM:
    def with_structured_output(self, *_, **__):
        return self

    def invoke(self, *_, **__):
        raise TimeoutError("Request timed out")


def test_llm_call_span_and_metrics(spans):
    before = metric("sql_agent_llm_calls_total", provider="fake", model_role="fast", outcome="success")
    llm = ScriptedLLM({SQLDraft: [_draft()]}, text=["Explanation."])
    structured_call(llm, SQLDraft, [HumanMessage("hi")], "fake", role="fast")
    chat_call(llm, [HumanMessage("hi")], "fake", role="fast")
    names = [s.name for s in spans.get_finished_spans()]
    assert names == ["llm.structured_output", "llm.chat"]
    span = spans.get_finished_spans()[0]
    assert span.attributes["gen_ai.system"] == "fake" and span.attributes["llm.model_role"] == "fast"
    assert metric("sql_agent_llm_calls_total", provider="fake", model_role="fast", outcome="success") == before + 2


def test_fallback_is_traced_counted_and_still_answers(spans, json_logs):
    before = metric("sql_agent_llm_fallback_total", primary_provider="groq", fallback_provider="google_genai")
    llm = FallbackLLM(_FailingLLM(), ScriptedLLM({SQLDraft: [_draft()]}), "google_genai", "groq")
    assert structured_call(llm, SQLDraft, [HumanMessage("hi")], "groq") == _draft()

    primary, backup = spans.get_finished_spans()
    assert primary.status.status_code == StatusCode.ERROR and primary.attributes["gen_ai.system"] == "groq"
    assert backup.attributes["llm.fallback"] is True and backup.attributes["gen_ai.system"] == "google_genai"
    assert metric("sql_agent_llm_fallback_total", primary_provider="groq", fallback_provider="google_genai") == before + 1
    (event,) = json_logs.events("llm_fallback_activated")
    assert event["error_type"] == "TimeoutError" and "timed out" not in json.dumps(event)


def test_fallback_failure_still_propagates(spans):
    llm = FallbackLLM(_FailingLLM(), _FailingLLM(), "google_genai", "groq")
    with pytest.raises(TimeoutError):
        structured_call(llm, SQLDraft, [HumanMessage("hi")], "groq")
    assert [s.status.status_code for s in spans.get_finished_spans()] == [StatusCode.ERROR, StatusCode.ERROR]


# ---------------------------------------------------------------- SQL spans
def test_sql_execution_span_and_metrics(db, spans, json_logs):
    before = metric("sql_agent_sql_executions_total", outcome="success")
    result = db.execute("SELECT * FROM Departments")
    (span,) = spans.get_finished_spans()
    assert span.name == "db.sqlite.execute"
    assert span.attributes["db.response.returned_rows"] == result.row_count == 8
    assert span.attributes["db.elapsed_ms"] == result.elapsed_ms  # reuses the executor's own timing
    assert "SELECT" not in json.dumps(dict(span.attributes))  # no SQL text
    assert metric("sql_agent_sql_executions_total", outcome="success") == before + 1
    assert json_logs.events("sql_execution_completed")[0]["row_count"] == 8


def test_sql_timeout_and_error_outcomes(db, spans):
    timeouts = metric("sql_agent_sql_executions_total", outcome="timeout")
    errors = metric("sql_agent_sql_executions_total", outcome="error")
    with pytest.raises(QueryTimeout):
        db.execute(INFINITE, timeout_s=0.2)
    with pytest.raises(Exception):
        db.execute("SELECT nope FROM Departments")
    assert metric("sql_agent_sql_executions_total", outcome="timeout") == timeouts + 1
    assert metric("sql_agent_sql_executions_total", outcome="error") == errors + 1
    assert [s.attributes["db.outcome"] for s in spans.get_finished_spans()] == ["timeout", "error"]
