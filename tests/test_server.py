import json

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aidbg.server.ai import AiProblem, ask
from aidbg.server.config import Settings
from aidbg.server.main import create_app

CODE = "def main():\n    user = None\n    return user.name\n"


def test_life_of_an_incident(client, fail, explained):
    event, root = fail(CODE)
    incident = explained(event)
    key = incident["id"]
    assert incident["count"] == 1 and incident["explanation"]["basis"] == "confirmed" and incident["explanation"]["patch"]
    assert explained(event)["count"] == 2
    row, = client.get("/api/v1/incidents").json()
    assert row["summary"].startswith("`user` was None") and row["day"][-1] == 2
    assert client.get("/api/v1/incidents", params={"search": "NAME_"}).json() == [] and client.get("/api/v1/incidents", params={"search": "attributeERR"}).json()
    assert client.patch(f"/api/v1/incidents/{key}", json={"status": "resolved", "note": "done"}).json()["note"] == "done"
    assert client.get("/api/v1/incidents?status=open").json() == []
    back = explained(event)
    assert back["status"] == "open" and back["came_back"] == 1
    client.patch(f"/api/v1/incidents/{key}", json={"status": "ignored"})
    assert explained(event)["status"] == "ignored"
    assert client.patch(f"/api/v1/incidents/{key}", json={"status": "gone"}).status_code == 422
    assert client.delete(f"/api/v1/incidents/{key}").status_code == 204 and client.get(f"/api/v1/incidents/{key}").status_code == 404
    assert client.get("/api/v1/overview").json()["day"][-1] == 0


def test_many_equal_errors_are_explained_once(client, fail, monkeypatch):
    event, _ = fail(CODE)
    service, calls = client.app.state.service, []
    original = service.analyse
    monkeypatch.setattr(service, "analyse", lambda key: calls.append(key) or original(key))
    for _ in range(3):
        client.post("/api/v1/ingest", json=event)
        service.work.join()
    for _ in range(40):
        client.post("/api/v1/ingest", json=event)
    service.work.join()
    assert len(calls) == 1
    incident = client.get(f"/api/v1/incidents/{calls[0]}").json()
    assert incident["count"] == 43 and len(incident["recent"]) == 20


def test_a_report_cannot_read_other_files(client, explained, tmp_path_factory):
    outside = tmp_path_factory.mktemp("other") / "secret.py"
    outside.write_text("KEY = 'very-private'\n")
    (client.settings.project / ".env").write_text("X=very-private")
    (client.settings.project / "link.py").symlink_to(outside)
    for name in (str(outside), "/etc/passwd", "../../etc/passwd", ".env", "link.py", "\0"):
        incident = explained({"error_type": "E", "frames": [{"filename": name, "lineno": 1, "own": True, "function": name}]})
        assert client.app.state.service.read(name) is None
        assert "very-private" not in json.dumps(incident) and "root:" not in json.dumps(incident)


def test_server_redacts_again(client, explained):
    incident = explained({"error_type": "E", "error_message": 'password="abcdef"', "frames": [{"filename": "x", "locals": {"token": "abcdef"}, "code": "f(token='abcdef')", "context": {"first": 1, "lines": ["api_key = 'abcdef'"]}}],
                          "request": {"headers": {"cookie": "abcdef"}}, "breadcrumbs": [{"message": "Bearer abcdef"}], "causes": [{"error_message": "https://u:abcdef@h"}]})
    assert "abcdef" not in json.dumps(incident)


@pytest.mark.parametrize("body", [{}, {"error_type": ""}, {"error_type": "x" * 500}, {"error_type": "E", "frames": "no"}, {"error_type": "E", "frames": [{"lineno": -1}]}, [1]])
def test_bad_reports(client, body):
    assert client.post("/api/v1/ingest", json=body).status_code == 422


def test_odd_but_valid_reports_do_not_stop_the_analysis(client, explained):
    for hint in ({"name": 5}, {"similar": "x", "name": "y"}, {"similar": [], "name": None}):
        for kind in ("KeyError", "AttributeError", "NameError", "TypeError"):
            incident = explained({"error_type": kind, "error_message": "'NoneType' object is not subscriptable" if kind == "TypeError" else "", "hint": hint, "frames": [{"filename": "a.py", "lineno": 0, "own": True, "function": str(hint)}]})
            assert incident["explanation"]


def test_large_reports_are_refused(client):
    assert client.post("/api/v1/ingest", content=b"x" * 1_100_000, headers={"Content-Type": "application/json"}).status_code == 413


def test_who_may_ask(client, tmp_path, monkeypatch):
    assert client.get("/api/v1/incidents", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/v1/incidents", headers={"Host": "evil.example"}).status_code == 401
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("ws://127.0.0.1/ws", headers={"Origin": "https://evil.example"}):
        pass
    monkeypatch.setenv("AIDBG_HOST", "0.0.0.0")
    with pytest.raises(SystemExit):
        create_app(Settings.load(tmp_path))
    monkeypatch.setenv("AIDBG_TOKEN", "tok")
    with TestClient(create_app(Settings.load(tmp_path)), base_url="http://debug.example", client=("10.0.0.9", 5)) as other:
        assert other.get("/api/v1/incidents").status_code == 401
        assert other.get("/api/v1/incidents", headers={"X-Aidbg-Token": "tok"}).status_code == 200
        assert other.get("/api/v1/incidents", headers={"Cookie": "aidbg_token=tok"}).status_code == 200


def test_live_message(client):
    with client.websocket_connect("ws://127.0.0.1/ws") as ws:
        client.post("/api/v1/ingest", json={"error_type": "E"})
        assert ws.receive_json() == {"type": "changed"}


def test_page_and_unknown_paths(client):
    assert "app.js" in client.get("/").text and "app.js" in client.get("/incidents/ABC").text
    assert client.get("/api/v1/nothing").status_code == 404
    assert "root:" not in client.get("/..%2f..%2f..%2fetc/passwd").text
    assert "script-src 'self'" in client.get("/").headers["content-security-policy"]


ANSWER = {"summary": "The lookup failed", "certainty": "high", "suggestion": "Check it", "check": ["the table"], "patch": None}
WRAP = {
    "anthropic": lambda t: {"content": [{"type": "text", "text": t}]}, "openai": lambda t: {"choices": [{"message": {"content": t}}]},
    "gemini": lambda t: {"candidates": [{"content": {"parts": [{"text": t}]}}]}, "ollama": lambda t: {"message": {"content": t}},
}


@pytest.mark.parametrize("provider", WRAP)
def test_ai_providers(tmp_path, provider):
    settings = Settings(tmp_path, ai_provider=provider, ai_model="m", ai_key="the-key")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=WRAP[provider]("Here it is:\n```json\n" + json.dumps(ANSWER) + "\n```"))
    result = ask(settings, "{}", httpx.Client(transport=httpx.MockTransport(handler)))
    assert result["summary"] == "The lookup failed" and result["model"] == f"{provider}/m"
    assert "the-key" not in str(seen[0].url), "a key in the address ends up in logs"
    for response, word in ((httpx.Response(401), "refused"), (httpx.Response(200, json=WRAP[provider]("no idea")), "could not be read"), (httpx.Response(200, text="<html>"), "could not be read")):
        with pytest.raises(AiProblem, match=word):
            ask(settings, "{}", httpx.Client(transport=httpx.MockTransport(lambda _, r=response: r)))


def test_ai_patch_is_only_shown_if_it_fits(client, fail, explained, monkeypatch):
    event, _ = fail(CODE)
    key = explained(event)["id"]
    assert client.post(f"/api/v1/incidents/{key}/ask").status_code == 502  # nothing configured
    good = "--- a/shop.py\n+++ b/shop.py\n@@ -1,3 +1,3 @@\n def main():\n-    user = None\n+    user = 1\n     return user.name"
    for patch, dropped in ((good, False), (good.replace("return user.name", "return other"), True), ("--- a/../x.py\n+++ b/../x.py\n@@ -0,0 +1 @@\n+x\n", True)):
        monkeypatch.setattr("aidbg.server.main.ask", lambda *_, p=patch: {**ANSWER, "patch": p, "model": "x/y"})
        o = client.post(f"/api/v1/incidents/{key}/ask").json()
        assert o["patch_dropped"] is dropped and bool(o["patch"]) is not dropped
