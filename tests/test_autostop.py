import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import httpx
import psycopg
import pytest

from app import azure_arm, db, wake
from ops import idle_stop, sync_dispatch

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "azure-autostop.ps1"
SERVER = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.DBforPostgreSQL/flexibleServers/pg"
APP = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.App/containerApps/rag-api"


@pytest.fixture(autouse=True)
def reset_wake(monkeypatch):
    monkeypatch.setattr(wake, "_last_attempt", 0.0)
    monkeypatch.delenv("POSTGRES_RESOURCE_ID", raising=False)
    monkeypatch.delenv("SYNC_GUARD_ENABLED", raising=False)


def test_wake_disabled_without_resource_id(monkeypatch):
    monkeypatch.setattr(wake, "Thread", lambda **kw: pytest.fail("must not start"))
    assert wake.trigger_start() is False


def test_wake_starts_stopped_server_once_per_minute(monkeypatch):
    monkeypatch.setenv("POSTGRES_RESOURCE_ID", SERVER)
    calls = []

    class SyncThread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(wake, "Thread", SyncThread)
    monkeypatch.setattr(azure_arm, "server_state", lambda _id: "Stopped")
    monkeypatch.setattr(azure_arm, "start_server", lambda _id: calls.append(_id))

    assert wake.trigger_start() is True
    assert wake.trigger_start() is True
    assert calls == [SERVER]


def test_wake_does_not_start_running_server(monkeypatch):
    monkeypatch.setenv("POSTGRES_RESOURCE_ID", SERVER)
    monkeypatch.setattr(azure_arm, "server_state", lambda _id: "Ready")
    monkeypatch.setattr(
        azure_arm, "start_server", lambda _id: pytest.fail("must not start")
    )
    wake._start()


def test_get_connection_reports_database_starting(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d")
    monkeypatch.setenv("POSTGRES_RESOURCE_ID", SERVER)

    def refuse(*args, **kwargs):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(db.psycopg, "connect", refuse)
    monkeypatch.setattr(
        wake, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})()
    )

    with pytest.raises(wake.DatabaseStarting) as info:
        db.get_connection()

    assert wake.describe(info.value, "default") == wake.STARTING_MESSAGE


def test_get_connection_error_unchanged_without_auto_stop(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d")

    def refuse(*args, **kwargs):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(db.psycopg, "connect", refuse)

    with pytest.raises(psycopg.OperationalError):
        db.get_connection()


@pytest.mark.parametrize(
    ("state", "requests", "uptime", "stops"),
    [
        ("Ready", 0, 30, True),
        ("Ready", 0, 27, True),
        ("Ready", 0, 5, False),
        ("Ready", 3, 30, False),
        ("Stopped", 0, 0, False),
        ("Starting", 0, 0, False),
    ],
)
def test_idle_stop_decisions(monkeypatch, state, requests, uptime, stops):
    stopped = []
    monkeypatch.setattr(azure_arm, "server_state", lambda _id: state)
    monkeypatch.setattr(azure_arm, "request_count", lambda _id, _m: requests)
    monkeypatch.setattr(azure_arm, "uptime_minutes", lambda _id, _m: uptime)
    monkeypatch.setattr(azure_arm, "stop_server", lambda _id: stopped.append(_id))

    idle_stop.run(SERVER, APP, 30)

    assert bool(stopped) is stops


def test_idle_stop_never_stops_when_check_fails(monkeypatch, capsys):
    stopped = []
    monkeypatch.setenv("POSTGRES_RESOURCE_ID", SERVER)
    monkeypatch.setenv("API_APP_RESOURCE_ID", APP)
    monkeypatch.setattr(azure_arm, "server_state", lambda _id: "Ready")

    def fail(*args):
        raise httpx.ConnectError("metrics unavailable")

    monkeypatch.setattr(azure_arm, "request_count", fail)
    monkeypatch.setattr(azure_arm, "stop_server", lambda _id: stopped.append(_id))

    assert idle_stop.main() == 1
    assert not stopped
    assert "idle check failed" in capsys.readouterr().err


def test_idle_stop_keeps_database_running_with_open_sync(monkeypatch):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setenv("SYNC_GUARD_ENABLED", "1")
    monkeypatch.setattr(idle_stop, "get_connection", lambda: nullcontext(conn))
    monkeypatch.setattr(azure_arm, "server_state", lambda _: "Ready")
    monkeypatch.setattr(azure_arm, "stop_server", lambda _: pytest.fail("must not stop"))
    assert "queued or running" in idle_stop.run(SERVER, APP, 30)


def test_idle_stop_holds_gate_until_server_starts_stopping(monkeypatch):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (False,)
    states = iter(["Ready", "Ready", "Stopping"])
    stopped = []
    monkeypatch.setenv("SYNC_GUARD_ENABLED", "1")
    monkeypatch.setattr(idle_stop, "get_connection", lambda: nullcontext(conn))
    monkeypatch.setattr(azure_arm, "server_state", lambda _: next(states))
    monkeypatch.setattr(azure_arm, "request_count", lambda *_: 0)
    monkeypatch.setattr(azure_arm, "uptime_minutes", lambda *_: 30)
    monkeypatch.setattr(azure_arm, "stop_server", lambda server: stopped.append(server))
    monkeypatch.setattr(idle_stop.time, "sleep", lambda _: None)
    assert "stop requested" in idle_stop.run(SERVER, APP, 30)
    assert stopped == [SERVER]
    assert conn.execute.call_count == 2


def test_dispatcher_does_not_wake_stopped_database(monkeypatch):
    monkeypatch.setenv("SYNC_POSTGRES_RESOURCE_ID", SERVER)
    monkeypatch.setattr(azure_arm, "server_state", lambda _: "Stopped")
    monkeypatch.setattr(sync_dispatch.jobs, "dispatch", lambda: pytest.fail("must not dispatch"))
    assert sync_dispatch.main() == 0


def test_dispatcher_propagates_dispatch_failure(monkeypatch):
    monkeypatch.setenv("SYNC_POSTGRES_RESOURCE_ID", SERVER)
    monkeypatch.setattr(azure_arm, "server_state", lambda _: "Ready")
    monkeypatch.setattr(sync_dispatch.jobs, "dispatch", lambda: False)
    assert sync_dispatch.main() == 1


def test_request_count_sums_metric_points(monkeypatch):
    body = {
        "value": [
            {
                "timeseries": [
                    {"data": [{"total": 2.0}, {}, {"total": 1.0}]},
                ]
            }
        ]
    }

    class Response:
        def json(self):
            return body

    monkeypatch.setattr(azure_arm, "_call", lambda *a, **k: Response())
    assert azure_arm.request_count(APP, 30) == 3


def test_uptime_minutes_counts_metric_points(monkeypatch):
    body = {
        "value": [
            {"timeseries": [{"data": [{"average": 1.0}, {}, {"average": 0.0}]}]},
        ]
    }

    class Response:
        def json(self):
            return body

    monkeypatch.setattr(azure_arm, "_call", lambda *a, **k: Response())
    assert azure_arm.uptime_minutes(SERVER, 30) == 2


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_autostop_script_parses():
    command = (
        "$e=$null;$t=$null;"
        "[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{SCRIPT}',[ref]$t,[ref]$e)|Out-Null;"
        "if($e.Count){$e|ForEach-Object Message;exit 1}"
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", command], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_autostop_script_requires_subscription():
    result = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPT),
            "-Suffix",
            "abc",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "SubscriptionId" in result.stdout + result.stderr


def test_autostop_script_never_echoes_arguments():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "if ($azArgs[0] -ne 'extension')" in text
    assert text.count("--command python --args ops/idle_stop.py") == 2
    assert "Write-Host $azArgs" not in text
    assert 'throw "Azure CLI step failed: $label' in text


def test_image_contains_idle_stop_entrypoint():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --chown=appuser:appuser ops/ ./ops/" in dockerfile
    assert "PYTHONPATH=/app" in dockerfile
