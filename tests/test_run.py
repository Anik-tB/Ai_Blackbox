"""The whole way: real programs, started with the real command, with a real server."""

import json
import os
import signal
import socket
import subprocess
import urllib.error
import urllib.request

import pytest

from conftest import PYTHON, ROOT, wait_for


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "my shop"  # a space in the path has to work
    folder.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIDBG_") and not k.endswith("_API_KEY")}

    def cli(*args, **kwargs):
        return subprocess.run([PYTHON, "-m", "aidbg.cli.main", *args], cwd=folder, env={**env, **kwargs.pop("env", {}), "COLUMNS": "200"}, capture_output=True, text=True, timeout=60, **kwargs)
    cli.folder, cli.port, cli.env = folder, port, env
    r = cli("up", "--port", str(port))
    assert r.returncode == 0, r.stdout + r.stderr
    yield cli
    assert "Stopped" in cli("down").stdout


def rows(cli):
    return json.loads(cli("incidents", "--json").stdout)


def test_python_script(project):
    (project.folder / "shop.py").write_text("def main():\n    user = None\n    return user.name\n\nprint('start', flush=True)\nmain()\n")
    r = project("run", PYTHON, "shop.py")
    assert r.returncode == 1 and r.stdout.startswith("start") and "AttributeError" in r.stderr and "aidbg explain" in r.stderr
    row, = rows(project)
    out = project("explain", row["id"]).stdout
    assert "`user` was None because line 2" in out and "confirmed" in out
    assert "+    if user is None:" in project("fix", row["id"]).stdout
    subprocess.run("git add shop.py && git -c user.name=a -c user.email=a@example.com commit -qm start", shell=True, cwd=project.folder, check=True)
    r = project("fix", row["id"], "--branch")
    assert "Applied" in r.stdout, r.stdout + r.stderr
    assert "user is None" in (project.folder / "shop.py").read_text()
    assert subprocess.run(["git", "branch", "--show-current"], cwd=project.folder, capture_output=True, text=True).stdout.startswith("fix/attributeerror-")
    assert project("fix", row["id"], "--apply").returncode == 1  # does not fit twice
    assert project("export", row["id"], "-o", "r.md").returncode == 0 and "## Suggested patch" in (project.folder / "r.md").read_text()
    assert "resolved" in project("resolve", row["id"]).stdout and rows(project) == []
    status = subprocess.run(["git", "status", "--porcelain", "-uall", ".aidbg"], cwd=project.folder, capture_output=True, text=True).stdout
    assert status.split() == ["??", ".aidbg/.gitignore"]


def test_program_keeps_its_own_packages_and_sitecustomize(project):
    (project.folder / "sitecustomize.py").write_text("import builtins\nbuiltins.mine = 1\n")
    (project.folder / "x.py").write_text("import sys\nprint(mine, 'httpx' in sys.modules, 'fastapi' in sys.modules, 'aidbg' in sys.modules)\n")
    assert project("run", PYTHON, "x.py", env={"PYTHONPATH": str(project.folder)}).stdout.strip() == "1 False False True"


def request(url, **kwargs):
    try:
        return urllib.request.urlopen(urllib.request.Request(url, **kwargs), timeout=5).status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return None


def serve(project, args, port):
    p = subprocess.Popen([PYTHON, "-m", "aidbg.cli.main", "run", *args], cwd=project.folder, env=project.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    wait_for(lambda: request(f"http://127.0.0.1:{port}/ok") == 200, 20)
    return p


FASTAPI = """
from fastapi import FastAPI
app = FastAPI()

@app.get("/ok")
def ok(): return 1

@app.get("/users/{name}")
def user(name: str):
    found = {"ann": {"age": 3}}.get(name)
    return found["age"]
"""
FLASK = """
from flask import Flask
app = Flask(__name__)

@app.get("/ok")
def ok(): return "1"

@app.get("/users/<name>")
def user(name):
    found = {"ann": {"age": 3}}.get(name)
    return str(found["age"])
"""
NODE = """
const server = require('http').createServer((req, res) => {
  if (req.url === '/ok') return res.end('1');
  try {
    const found = { ann: { age: 3 } }[req.url.split('/')[2].split('?')[0]];
    res.end(String(found.age));
  } catch (error) { console.error(error); res.statusCode = 500; res.end(); }
});
server.listen(PORT);
"""


@pytest.mark.parametrize("kind", ["fastapi", "flask", "node"])
def test_web_servers_without_any_change_to_their_code(project, kind):
    port = project.port + 1 if project.port < 65000 else project.port - 1
    if kind == "node":
        (project.folder / "web.js").write_text(NODE.replace("PORT", str(port)))
        args = ["node", "web.js"]
    else:
        (project.folder / "web.py").write_text(FASTAPI if kind == "fastapi" else FLASK)
        args = [PYTHON, "-m", "uvicorn", "web:app", "--port", str(port)] if kind == "fastapi" else [PYTHON, "-m", "flask", "--app", "web", "run", "--port", str(port)]
    p = serve(project, args, port)
    try:
        for _ in range(3):
            assert request(f"http://127.0.0.1:{port}/users/bob?token=geheim", headers={"Cookie": "a=geheim"}) == 500
        assert request(f"http://127.0.0.1:{port}/ok") == 200
        row = wait_for(lambda: next((r for r in rows(project) if r["count"] == 3), None))
        incident = json.loads(project("explain", row["id"], "--json").stdout)
        assert "`found` was " in incident["explanation"]["summary"] and incident["explanation"]["patch"]
        assert "geheim" not in json.dumps(incident)
        if kind != "node":
            assert incident["event"]["request"]["path"] == "/users/bob" and row["severity"] == "high"
    finally:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(10)


def test_node_ends_as_without_the_agent(project):
    for name, code in (("a.js", "console.log('x');\nlet u = null;\nu.name;\n"), ("b.js", "Promise.reject(new RangeError('later'));\nsetTimeout(() => console.log('never'), 500);\n"),
                       ("c.js", "process.on('uncaughtException', () => { console.log('handled'); process.exitCode = 7; });\nthrow new Error('own handler');\n"), ("d.mjs", "const o = {};\no.a.b;\n")):
        (project.folder / name).write_text(code)
        plain = subprocess.run(["node", name], cwd=project.folder, capture_output=True, text=True)
        watched = project("run", "node", name)
        assert (plain.returncode, plain.stdout) == (watched.returncode, watched.stdout), name
    found = {r["error_message"] for r in rows(project)}
    assert "later" in found and "own handler" in found and len(found) == 4, found


def test_other_programs(project):
    r = project("run", "sh", "-c", "echo hello >&2; echo 'panic: index out of range' >&2; exit 3")
    assert r.returncode == 3 and "hello" in r.stderr
    row, = rows(project)
    assert row["error_message"] == "panic: index out of range"
    assert project("run", "sh", "-c", "echo warning >&2").returncode == 0 and len(rows(project)) == 1
    assert project("run", "no-such-program").returncode == 1


def test_without_a_server_the_program_still_runs(tmp_path):
    (tmp_path / "a.py").write_text("print('fine')\nraise SystemExit(4)\n")
    env = {**os.environ, "AIDBG_URL": "http://127.0.0.1:9"}
    r = subprocess.run([PYTHON, "-m", "aidbg.cli.main", "run", PYTHON, "a.py"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 4 and r.stdout == "fine\n" and "aidbg up" in r.stderr


def test_down_only_stops_its_own_server(project, tmp_path):
    other = subprocess.Popen(["sleep", "30"])
    try:
        folder = tmp_path / "second"
        (folder / ".aidbg").mkdir(parents=True)
        # The number in the file belongs to another program by now
        (folder / ".aidbg/server.json").write_text(json.dumps({"pid": other.pid, "port": project.port}))
        r = subprocess.run([PYTHON, "-m", "aidbg.cli.main", "down"], cwd=folder, env=project.env, capture_output=True, text=True)
        assert "Not running" in r.stdout and other.poll() is None
        assert "Running" in project("status").stdout
        r = subprocess.run([PYTHON, "-m", "aidbg.cli.main", "up", "--port", str(project.port)], cwd=folder, env=project.env, capture_output=True, text=True)
        assert r.returncode == 1 and "another project" in r.stderr
    finally:
        other.kill()


def test_package_contains_everything():
    listed = subprocess.run([PYTHON, "-c", "import aidbg.server.main as m, aidbg.cli.main as c; print((m.WEB/'app.js').exists(), (c.AGENT/'attach/sitecustomize.py').exists(), (c.AGENT/'node_agent.cjs').exists())"], cwd=ROOT, capture_output=True, text=True).stdout
    assert listed.split() == ["True"] * 3


def test_dashboard_script_can_be_read():
    code = (ROOT / "aidbg/web/app.js").read_text()
    r = subprocess.run(["node", "--check", "--input-type=module", "-"], input=code, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
