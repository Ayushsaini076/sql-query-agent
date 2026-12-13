#!/usr/bin/env bash
# Run the observability stack on this machine, without Docker Compose:
#   Loki (logs store), Alloy (tails the app's log file -> Loki), Prometheus (scrapes /metrics),
#   Jaeger (receives OTLP traces from the app; binary, or Docker as a fallback).
#
#   observability/run-local.sh start | stop | status
#
# Binaries are taken from ALLOY_BIN / LOKI_BIN / PROMETHEUS_BIN / JAEGER_BIN, else from PATH.
# Put those variables in observability/.env.local (git-ignored) to avoid exporting them each time.
# Then start the app with the matching settings (see docs/OBSERVABILITY.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OBS="$ROOT/observability"
RUN="$OBS/.run"    # pid files and each component's own output
DATA="$OBS/data"   # Loki chunks, Prometheus TSDB
LOGS="$OBS/logs"   # the app's JSON log file (LOG_FILE) that Alloy tails
JAEGER_IMAGE="jaegertracing/jaeger:2.23.0"
JAEGER_CONTAINER="sql-agent-jaeger"

# shellcheck disable=SC1091
[[ -f "$OBS/.env.local" ]] && source "$OBS/.env.local"

bin() { # bin <ENV_VAR> <command name>
  local value="${!1:-}"
  if [[ -n "$value" ]]; then echo "$value"; else command -v "$2" 2>/dev/null || true; fi
}

running() { [[ -f "$RUN/$1.pid" ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

launch() { # launch <name> <command...>
  local name="$1"; shift
  if running "$name"; then echo "  $name: already running (pid $(cat "$RUN/$name.pid"))"; return; fi
  # setsid: own session, so closing the terminal (or the tool) that started it doesn't stop it.
  nohup setsid "$@" >"$RUN/$name.out" 2>&1 </dev/null &
  echo $! >"$RUN/$name.pid"
  echo "  $name: started (pid $!, output in observability/.run/$name.out)"
}

need() { # need <name> <path>
  if [[ -z "$2" || ! -x "$2" ]]; then
    echo "  $1: binary not found; set ${1^^}_BIN in observability/.env.local" >&2
    return 1
  fi
}

start() {
  mkdir -p "$RUN" "$DATA/loki" "$DATA/prometheus" "$DATA/alloy" "$LOGS"
  cd "$ROOT"
  local loki alloy prometheus jaeger
  loki="$(bin LOKI_BIN loki)"; alloy="$(bin ALLOY_BIN alloy)"
  prometheus="$(bin PROMETHEUS_BIN prometheus)"; jaeger="$(bin JAEGER_BIN jaeger)"

  echo "Starting the observability stack:"
  need loki "$loki" && LOKI_DATA_DIR="$DATA/loki" launch loki "$loki" \
    -config.file="$OBS/loki/loki-config.yaml" -config.expand-env=true
  need alloy "$alloy" && SQL_AGENT_LOG_GLOB="$LOGS/*.log" LOKI_URL="http://localhost:3100" launch alloy \
    "$alloy" run "$OBS/alloy/config.alloy" --storage.path="$DATA/alloy" --server.http.listen-addr=127.0.0.1:12345
  need prometheus "$prometheus" && launch prometheus "$prometheus" \
    --config.file="$OBS/prometheus/prometheus.yml" --storage.tsdb.path="$DATA/prometheus" \
    --web.listen-address=127.0.0.1:9090
  if [[ -n "$jaeger" ]]; then
    launch jaeger "$jaeger"  # Jaeger v2 all-in-one defaults: UI :16686, OTLP :4317 (gRPC) / :4318 (HTTP)
  elif docker info >/dev/null 2>&1; then
    docker start "$JAEGER_CONTAINER" >/dev/null 2>&1 || docker run -d --name "$JAEGER_CONTAINER" \
      -p 127.0.0.1:16686:16686 -p 127.0.0.1:4318:4318 "$JAEGER_IMAGE" >/dev/null
    echo "  jaeger: running in Docker ($JAEGER_CONTAINER)"
  else
    echo "  jaeger: no JAEGER_BIN and Docker is unavailable; traces will not be collected" >&2
  fi
  cat <<EOF

Start the app with (from backend/):
  LOG_FILE=../observability/logs/sql-agent.log OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \\
    .venv/bin/uvicorn app.main:app --port 8000 --no-access-log

UIs: Prometheus http://localhost:9090  Jaeger http://localhost:16686  Alloy http://localhost:12345
     Grafana: python3 observability/grafana/provision.py (once), then the "SQL Query Agent" dashboard.
EOF
}

stop() {
  for name in alloy prometheus loki jaeger; do
    if running "$name"; then
      kill "$(cat "$RUN/$name.pid")" && echo "  $name: stopped"
    fi
    rm -f "$RUN/$name.pid"
  done
  if docker info >/dev/null 2>&1 && docker ps -q -f "name=^${JAEGER_CONTAINER}$" | grep -q .; then
    docker stop "$JAEGER_CONTAINER" >/dev/null && echo "  jaeger: container stopped"
  fi
}

status() {
  for name in loki alloy prometheus jaeger; do
    if running "$name"; then echo "  $name: running (pid $(cat "$RUN/$name.pid"))"; else echo "  $name: not running"; fi
  done
  for check in "loki http://localhost:3100/ready" "prometheus http://localhost:9090/-/ready" \
               "alloy http://localhost:12345/-/ready" "jaeger http://localhost:16686/" "app http://localhost:8000/health"; do
    set -- $check
    printf "  %-10s %s -> %s\n" "$1" "$2" "$(curl -s -o /dev/null -w '%{http_code}' "$2" || true)"
  done
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 2 ;;
esac
