"""Load the SQL agent's datasources and dashboard into an already running Grafana via its HTTP API.

docker-compose.yml provisions its own Grafana from files; use this script for a Grafana you
already run (e.g. a system service on :3000). Re-running it updates everything in place.

    GRAFANA_AUTH=admin:<password> python3 observability/grafana/provision.py

Environment: GRAFANA_URL (http://localhost:3000), GRAFANA_AUTH (user:password, default admin:admin)
or GRAFANA_TOKEN (service account token), and PROMETHEUS_URL / LOKI_URL / JAEGER_URL for the
datasource URLs as Grafana's server will see them (defaults: localhost ports).
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml  # PyYAML (installed with the backend requirements, and on most systems)

HERE = Path(__file__).resolve().parent
FOLDER_UID = "sql-query-agent-folder"
DEFAULT_URLS = {
    "PROMETHEUS_URL": "http://localhost:9090",
    "LOKI_URL": "http://localhost:3100",
    "JAEGER_URL": "http://localhost:16686",
}


def _expand(text: str) -> str:
    """Grafana's provisioning interpolation: ${VAR} from the environment, $$ is a literal $."""
    text = re.sub(r"(?<!\$)\$\{(\w+)\}", lambda m: os.environ.get(m[1], DEFAULT_URLS.get(m[1], "")), text)
    return text.replace("$$", "$")


class Grafana:
    def __init__(self) -> None:
        self.base = os.environ.get("GRAFANA_URL", "http://localhost:3000").rstrip("/")
        if token := os.environ.get("GRAFANA_TOKEN"):
            self.auth = f"Bearer {token}"
        else:
            creds = os.environ.get("GRAFANA_AUTH", "admin:admin").encode()
            self.auth = "Basic " + base64.b64encode(creds).decode()

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": self.auth, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")


def main() -> int:
    grafana = Grafana()
    status, _ = grafana.call("GET", "/api/datasources")
    if status == 401:
        print("Grafana rejected the credentials: set GRAFANA_AUTH=user:password or GRAFANA_TOKEN.", file=sys.stderr)
        return 1

    config = yaml.safe_load(_expand((HERE / "provisioning/datasources/datasources.yaml").read_text()))
    for ds in config["datasources"]:
        status, _ = grafana.call("GET", f"/api/datasources/uid/{ds['uid']}")
        if status == 200:
            status, body = grafana.call("PUT", f"/api/datasources/uid/{ds['uid']}", ds)
        else:
            status, body = grafana.call("POST", "/api/datasources", ds)
        print(f"datasource {ds['name']:<24} {ds['url']:<26} -> {status} {body.get('message', '')}")
        if status >= 300:
            return 1

    dashboard = json.loads((HERE / "dashboards/sql-query-agent.json").read_text())
    dashboard.pop("id", None)

    # Folders and dashboards share one uid namespace in Grafana 12, so the folder needs its own uid.
    # An earlier version of this script gave the folder the dashboard's uid; remove that folder
    # if it is still empty, or the dashboard can never be saved.
    status, folder = grafana.call("GET", f"/api/folders/{dashboard['uid']}")
    if status == 200:
        _, contents = grafana.call("GET", f"/api/search?folderUIDs={dashboard['uid']}")
        if contents:
            print(f"folder '{folder.get('title')}' uses the dashboard's uid and is not empty; "
                  "move its dashboards out and delete it, then re-run.", file=sys.stderr)
            return 1
        status, body = grafana.call("DELETE", f"/api/folders/{dashboard['uid']}")
        print(f"removed empty folder with the dashboard's uid -> {status} {body.get('message', '')}")

    status, body = grafana.call("POST", "/api/folders", {"uid": FOLDER_UID, "title": "SQL Query Agent"})
    if status not in (200, 409, 412):  # 409/412: folder already exists
        print(f"folder -> {status} {body.get('message', body)}", file=sys.stderr)
        return 1
    status, body = grafana.call("POST", "/api/dashboards/db",
                                {"dashboard": dashboard, "folderUid": FOLDER_UID, "overwrite": True})
    if status >= 300:
        print(f"dashboard SQL Query Agent -> {status} {body.get('message', body)}", file=sys.stderr)
        return 1
    print(f"dashboard SQL Query Agent -> {status} {grafana.base}{body.get('url', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
