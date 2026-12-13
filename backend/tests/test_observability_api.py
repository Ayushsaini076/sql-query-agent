"""API-level observability: /ask, /health, /metrics, request-id/log/trace correlation and a
controlled LLM failure (the "debugging story" scenario, injected through a fake model)."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from opentelemetry.trace import StatusCode

from app.agent.models import IntentDecision, SQLDraft
from app.config import Settings
from app.main import create_app
from tests.conftest import decision, draft, metric
from tests.fakes import ScriptedLLM

QUESTION = "How many departments are there?"


def _settings(tmp_path, db_path, **overrides):
    return Settings(_env_file=None, database_path=db_path, checkpoint_path=tmp_path / "cp.db",
                    static_dir=tmp_path / "none", **overrides)


@pytest.fixture
def client(tmp_path, db_path):
    llm = ScriptedLLM(
        structured={IntentDecision: [decision("generate_sql")] * 10, SQLDraft: [draft("SELECT * FROM Departments")] * 10},
    )
    with TestClient(create_app(_settings(tmp_path, db_path, anthropic_api_key="test"), llm=llm)) as c:
        yield c


LLM_ERROR = " ".join(["upstream", "LLM", "timed", "out"])  # built at runtime: absent from source lines


def _timeout(_messages):
    raise TimeoutError(LLM_ERROR)


@pytest.fixture
def failing_client(tmp_path, db_path):
    """Controlled failure: the router LLM call times out on every request."""
    llm = ScriptedLLM(structured={IntentDecision: [_timeout] * 5})
    with TestClient(create_app(_settings(tmp_path, db_path), llm=llm)) as c:
        yield c


# --------------------------------------------------------------------- /ask
def test_ask_runs_the_graph_and_returns_ids(client, spans):
    r = client.post("/ask", json={"question": QUESTION})
    assert r.status_code == 200
    body = r.json()
    assert body["response"]["type"] == "sql" and body["response"]["results"]["row_count"] == 8
    assert body["request_id"] == r.headers["X-Request-ID"]
    server = next(s for s in spans.get_finished_spans() if s.name == "POST /ask")
    assert body["trace_id"] == format(server.context.trace_id, "032x")


@pytest.mark.parametrize("payload", [{"question": ""}, {"question": "   "}, {}, {"question": "x" * 4001}])
def test_ask_rejects_invalid_questions_before_the_graph(client, payload):
    runs = metric("sql_agent_agent_runs_total", outcome="success")
    r = client.post("/ask", json=payload)
    assert r.status_code == 422 and r.headers["X-Request-ID"]
    assert metric("sql_agent_agent_runs_total", outcome="success") == runs  # the agent never ran


def test_ask_does_not_keep_conversations(client, tmp_path):
    client.post("/ask", json={"question": QUESTION})
    with sqlite3.connect(tmp_path / "cp.db") as conn:
        threads = {r[0] for r in conn.execute("SELECT DISTINCT thread_id FROM checkpoints")}
    assert not any(t.startswith("ask-") for t in threads)


def test_ask_without_llm_is_503(tmp_path, db_path):
    with TestClient(create_app(_settings(tmp_path, db_path, llm_provider="anthropic", anthropic_api_key=None))) as c:
        assert c.post("/ask", json={"question": QUESTION}).status_code == 503
        health = c.get("/health")
        assert health.status_code == 503 and health.json() == {"status": "degraded", "llm_ready": False}


# ------------------------------------------------------------------- /health
def test_health_endpoints(client):
    assert client.get("/health").json() == {"status": "ok", "llm_ready": True}
    legacy = client.get("/api/health").json()
    assert legacy["status"] == "ok" and set(legacy) >= {"llm_ready", "provider", "model", "fallback_provider"}


# ------------------------------------------------------------------ /metrics
def test_metrics_endpoint_counts_requests_but_not_itself(client):
    ok = metric("sql_agent_http_requests_total", method="POST", route="/ask", status_code="200")
    bad = metric("sql_agent_http_requests_total", method="POST", route="/ask", status_code="422")
    hist = metric("sql_agent_http_request_duration_seconds_count", method="POST", route="/ask")
    client.post("/ask", json={"question": QUESTION})
    client.post("/ask", json={"question": ""})
    r = client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "sql_agent_agent_runs_total" in r.text
    assert metric("sql_agent_http_requests_total", method="POST", route="/ask", status_code="200") == ok + 1
    assert metric("sql_agent_http_requests_total", method="POST", route="/ask", status_code="422") == bad + 1
    assert metric("sql_agent_http_request_duration_seconds_count", method="POST", route="/ask") == hist + 2
    assert 'route="/metrics"' not in client.get("/metrics").text


def test_metric_labels_never_contain_ids_or_user_input(client):
    client.post("/api/chat", json={"session_id": "session-label-check", "message": QUESTION},
                headers={"X-Request-ID": "request-label-check"})
    client.delete("/api/sessions/session-label-check")
    text = client.get("/metrics").text
    for leaked in ("session-label-check", "request-label-check", QUESTION, "SELECT"):
        assert leaked not in text
    assert 'route="/api/sessions/{session_id}"' in text


# --------------------------------------------------- correlation and safety
def test_logs_share_request_and_trace_ids_and_omit_user_content(client, json_logs):
    r = client.post("/ask", json={"question": QUESTION}, headers={"X-Request-ID": "demo-request-0001"})
    assert r.headers["X-Request-ID"] == "demo-request-0001"
    request_logs = [e for e in json_logs.entries if e.get("request_id") == "demo-request-0001"]
    messages = [e["message"] for e in request_logs]
    for event in ("http_request_started", "agent_run_started", "sql_execution_completed",
                  "agent_run_completed", "http_request_completed"):
        assert event in messages
    assert {e["trace_id"] for e in request_logs} == {r.json()["trace_id"]}
    dumped = "\n".join(json_logs.lines)
    assert QUESTION not in dumped and "SELECT" not in dumped


def test_trace_follows_the_workflow(client, spans):
    client.post("/ask", json={"question": QUESTION})
    finished = spans.get_finished_spans()
    by_id = {s.context.span_id: s for s in finished}
    run = next(s for s in finished if s.name == "agent.run")
    assert by_id[run.parent.span_id].name == "POST /ask"
    nodes = [s.name for s in finished if s.name.startswith("agent.node.") and s.parent.span_id == run.context.span_id]
    assert nodes == [f"agent.node.{n}" for n in (
        "guard_input", "classify_intent", "retrieve_schema", "generate_sql", "validate_sql", "analyze_sql",
        "execute_sql", "generate_explanation", "respond")]
    parent_of = lambda name: by_id[next(s for s in finished if s.name == name).parent.span_id].name
    assert parent_of("db.sqlite.execute") == "agent.node.execute_sql"
    assert parent_of("llm.chat") == "agent.node.generate_explanation"
    assert len({s.context.trace_id for s in finished}) == 1


def test_independent_requests_get_independent_traces(client, spans):
    a = client.post("/ask", json={"question": QUESTION}).json()["trace_id"]
    b = client.post("/ask", json={"question": QUESTION}).json()["trace_id"]
    assert a != b


# --------------------------------------------------- controlled failure
def test_llm_failure_is_visible_in_response_logs_metrics_and_trace(failing_client, spans, json_logs):
    failed_runs = metric("sql_agent_agent_runs_total", outcome="error")
    node_errors = metric("sql_agent_node_errors_total", node="classify_intent", error_type="TimeoutError")

    r = failing_client.post("/ask", json={"question": QUESTION})

    assert r.status_code == 502 and "took too long" in r.json()["detail"]  # sanitized client error
    (log,) = json_logs.events("agent_run_failed")
    assert log["request_id"] == r.headers["X-Request-ID"] and log["exception_type"] == "TimeoutError"
    assert LLM_ERROR not in json.dumps(log)
    assert metric("sql_agent_agent_runs_total", outcome="error") == failed_runs + 1
    assert metric("sql_agent_node_errors_total", node="classify_intent", error_type="TimeoutError") == node_errors + 1
    errored = [s.name for s in spans.get_finished_spans() if s.status.status_code == StatusCode.ERROR]
    assert errored[:3] == ["llm.structured_output", "agent.node.classify_intent", "agent.run"]


# ------------------------------------------------- existing API unchanged
def test_stream_still_works_and_is_traced(client, spans):
    with client.stream("POST", "/api/chat/stream", json={"session_id": "session-obs-01", "message": "departments"}) as r:
        assert r.headers["X-Request-ID"]
        body = r.read().decode()
    assert "event: result" in body
    run = next(s for s in spans.get_finished_spans() if s.name == "agent.run")
    assert run.attributes["agent.entrypoint"] == "chat_stream" and run.attributes["agent.outcome"] == "success"
