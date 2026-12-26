import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aidbg.agent import collector
from aidbg.server.config import Settings
from aidbg.server.main import create_app


class Box:
    def __init__(self):
        self.events = []

    def send(self, event):
        self.events.append(event)
        return True


@pytest.fixture
def box():
    before, new = collector._transport, Box()
    collector.set_transport(new)
    yield new
    collector.set_transport(before)


@pytest.fixture
def fail(tmp_path, box, monkeypatch):
    """Runs a small program from a file and returns (event, project folder)."""
    def _(code: str, name: str = "shop.py", call: str = "main()"):
        path = tmp_path / name
        path.write_text(code)
        monkeypatch.syspath_prepend(str(tmp_path))
        scope = {"__name__": name.removesuffix(".py"), "__file__": str(path)}
        try:
            exec(compile(code, str(path), "exec"), scope)
            exec(call, scope)
        except Exception as error:
            assert collector.capture_exception(error)
        return box.events[-1], tmp_path
    return _


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("AIDBG_") or name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    settings = Settings.load(tmp_path)
    with TestClient(create_app(settings), base_url="http://127.0.0.1", client=("127.0.0.1", 5)) as c:
        c.settings = settings
        yield c


@pytest.fixture
def explained(client):
    def _(event):
        r = client.post("/api/v1/ingest", json=event)
        assert r.status_code == 202, r.text
        client.app.state.service.work.join()
        return client.get(f"/api/v1/incidents/{r.json()['incident']}").json()
    return _


ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


def wait_for(check, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if value := check():
            return value
        time.sleep(0.05)
    raise AssertionError("waited too long")
