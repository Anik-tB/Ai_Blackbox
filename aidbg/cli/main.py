"""The command line: aidbg up, run, incidents, explain, fix..."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Optional

import httpx
import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.syntax import Syntax
from rich.table import Table

from aidbg import __version__
from aidbg.analyzer.git import run_git
from aidbg.server.config import FOLDER, Settings, read_config

app = typer.Typer(help="Records why a program failed, explains it, and suggests a fix.", no_args_is_help=True, add_completion=False)
console, errors = Console(), Console(stderr=True)
AGENT = Path(__file__).resolve().parent.parent / "agent"
Key = Annotated[str, typer.Argument(help="Incident ID, for example 1A2B3C4D")]
Json = Annotated[bool, typer.Option("--json", help="Print JSON for other programs")]


def find_project() -> Path:
    """The folder with .aidbg, here or above, or else the root of the Git repository, or else this folder."""
    here = Path.cwd()
    for mark in (FOLDER, ".git"):
        for folder in (here, *here.parents):
            if (folder / mark).exists() and folder != Path.home():
                return folder
    return here


def fail(message: str) -> None:
    errors.print(f"[red]{escape(message)}[/red]")
    raise typer.Exit(1)


def state(project: Path) -> dict:
    try:
        return json.loads((project / FOLDER / "server.json").read_text())
    except (OSError, ValueError):
        return {}


def server_url(project: Path) -> str:
    if url := os.environ.get("AIDBG_URL") or read_config(project).get("server"):
        return str(url).rstrip("/")
    return f"http://127.0.0.1:{state(project).get('port') or Settings.load(project).port}"


def headers(project: Path) -> dict:
    token = Settings.load(project).token
    return {"X-Aidbg-Token": token} if token else {}


def call(method: str, path: str, timeout: float = 10, **kwargs: Any) -> Any:
    project = find_project()
    url = server_url(project)
    try:
        response = httpx.request(method, f"{url}/api/v1{path}", headers=headers(project), timeout=timeout, trust_env=False, **kwargs)
    except httpx.HTTPError:
        fail(f"No aidbg server answers at {url}. Start it with: aidbg up")
    if response.status_code >= 400:
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = f"The server answered with error {response.status_code}."
        fail(detail if isinstance(detail, str) else json.dumps(detail))
    return response.json() if response.content else None


def health(url: str) -> dict | None:
    try:
        data = httpx.get(f"{url}/api/v1/health", timeout=1, trust_env=False).json()
        return data if data.get("app") == "aidbg" else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def prepare(project: Path) -> Path:
    folder = project / FOLDER
    folder.mkdir(mode=0o700, exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Recorded errors can contain private data\n*\n!.gitignore\n!config.yaml\n")
    return folder


@app.command()
def init(service: Annotated[Optional[str], typer.Option("--service", "-s", help="Name of the program")] = None) -> None:
    """Create .aidbg/config.yaml in this project."""
    project = find_project()
    path = prepare(project) / "config.yaml"
    if path.exists():
        fail(f"{path} already exists.")
    path.write_text(yaml.safe_dump({"service": service or project.name, "port": 8765, "ai": {"provider": "", "model": ""}}, sort_keys=False))
    console.print(f"Created {escape(str(path))}\nNext: [bold]aidbg up[/bold], then [bold]aidbg run python app.py[/bold]")


@app.command()
def up(port: Annotated[Optional[int], typer.Option("--port", "-p")] = None) -> None:
    """Start the server and the dashboard in the background."""
    project = find_project()
    folder = prepare(project)
    port = port or Settings.load(project).port
    url = f"http://127.0.0.1:{port}"
    running = health(url)
    if running:
        if running["pid"] == state(project).get("pid"):
            console.print(f"Already running: {url}")
            return
        fail(f"The aidbg server of another project uses port {port}. Choose another one with --port.")
    env = {**os.environ, "AIDBG_PORT": str(port), "AIDBG_PROJECT": str(project)}
    env.pop("AIDBG_ENDPOINT", None)
    log_path = folder / "server.log"
    with open(log_path, "w") as log:
        process = subprocess.Popen([sys.executable, "-m", "aidbg.server.main"], stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    for _ in range(100):
        time.sleep(0.1)
        found = health(url)
        if found and found["pid"] == process.pid:
            (folder / "server.json").write_text(json.dumps({"pid": process.pid, "port": port}))
            console.print(f"[green]Running:[/green] {url}\nWatch a program with [bold]aidbg run python app.py[/bold]")
            return
        if process.poll() is not None:
            break
    process.terminate()
    fail(f"The server did not start. The reason is in {log_path}:\n" + "\n".join(log_path.read_text().splitlines()[-5:]))


@app.command()
def down() -> None:
    """Stop the server of this project."""
    project = find_project()
    known = state(project)
    # A process ID can belong to another program by now, so only trust what the server itself says
    found = health(f"http://127.0.0.1:{known.get('port')}") if known else None
    if not found or found["pid"] != known.get("pid"):
        (project / FOLDER / "server.json").unlink(missing_ok=True)
        console.print("Not running.")
        return
    os.kill(found["pid"], signal.SIGTERM)
    for _ in range(50):
        time.sleep(0.1)
        if not health(f"http://127.0.0.1:{known['port']}"):
            break
    (project / FOLDER / "server.json").unlink(missing_ok=True)
    console.print("Stopped.")


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True, "allow_interspersed_args": False})
def run(ctx: typer.Context, command: Annotated[str, typer.Argument(help="The program, for example python, node or ./server")]) -> None:
    """Run a program and record its errors. The program behaves as usual."""
    project = find_project()
    url = server_url(project)
    env = {**os.environ, "AIDBG_ENDPOINT": f"{url}/api/v1/ingest", "AIDBG_SERVICE": str(read_config(project).get("service") or project.name)}
    if token := Settings.load(project).token:
        env["AIDBG_TOKEN"] = token
    # Both agents are always attached: a Makefile or npm script can start Python as well as Node
    env["PYTHONPATH"] = os.pathsep.join([str(AGENT / "attach"), *filter(None, [os.environ.get("PYTHONPATH")])])
    env["AIDBG_NODE_AGENT"] = str(AGENT / "node_agent.cjs")
    env["NODE_OPTIONS"] = f'{os.environ.get("NODE_OPTIONS", "")} --require "{AGENT / "node_agent.cjs"}"'.strip()
    if not health(url):
        errors.print(f"[yellow]aidbg: no server at {url}, so errors are not recorded. Start it with: aidbg up[/yellow]")
    started = time.time()
    name = Path(command).name
    knows = re.match(r"(python|node|npm|npx|yarn|pnpm|uvicorn|gunicorn|flask|pytest|django|celery|uv|poetry|make)", name)
    try:
        process = subprocess.Popen([command, *ctx.args], env=env, stderr=None if knows else subprocess.PIPE)
    except OSError as error:
        fail(f"{command} could not be started: {error.strerror}")
    tail = b""
    # Ctrl+C reaches the program too. Let it end by itself, and only then stop.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        if process.stderr:
            while chunk := process.stderr.read1(65536):  # shown at once, not at the end
                sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()
                tail = (tail + chunk)[-20_000:]
        code = process.wait()
    finally:
        signal.signal(signal.SIGINT, previous)
    if process.stderr and code not in (0, -signal.SIGINT, -signal.SIGTERM):
        report_crash(url, env, name, code, tail.decode(errors="replace"))
    recorded(url, project, started)
    raise typer.Exit(code if code >= 0 else 128 - code)


def report_crash(url: str, env: dict, name: str, code: int, text: str) -> None:
    """For programs without an agent: what they wrote before they ended is all there is."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    found = next((line for line in lines if re.match(r"(panic|fatal error|fatal|error|exception in thread|thread '.*' panicked|terminate called|.*\b\w+(Error|Exception)\b.*:)", line, re.I)), None)
    reason = f"ended by signal {signal.Signals(-code).name}" if code < 0 else f"ended with code {code}"
    event = {"error_type": "Crash" if code < 0 or found else "ExitCode", "error_message": found or (lines[-1] if lines else f"{name} {reason}"), "tags": {"service": env["AIDBG_SERVICE"], "language": name},
             "breadcrumbs": [{"time": time.time(), "category": "output", "level": "error", "message": line[:300]} for line in lines[-30:]], "extra": {"end": reason}, "system": {"command": name, "cwd": os.getcwd()}}
    try:
        httpx.post(f"{url}/api/v1/ingest", json=event, headers={"X-Aidbg-Token": env.get("AIDBG_TOKEN", "")}, timeout=3, trust_env=False)
    except httpx.HTTPError:
        pass


def recorded(url: str, project: Path, since: float) -> None:
    try:
        rows = httpx.get(f"{url}/api/v1/incidents", headers=headers(project), timeout=2, trust_env=False).json()
        for row in [r for r in rows if r["last_seen"] >= since][:5]:
            errors.print(f"[yellow]aidbg recorded {escape(row['error_type'])}:[/yellow] aidbg explain {row['id']}")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass


def ago(moment: float) -> str:
    seconds = time.time() - moment
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{int(seconds // size)} {unit} ago"
    return "just now"


@app.command()
def incidents(status: Annotated[Optional[str], typer.Option(help="open, resolved or ignored")] = "open", all_: Annotated[bool, typer.Option("--all", "-a")] = False,
              severity: Annotated[Optional[str], typer.Option("--severity", "-s")] = None, search: Annotated[Optional[str], typer.Option("--search")] = None, json_output: Json = False) -> None:
    """List recorded problems. Equal errors count as one."""
    rows = call("GET", "/incidents", params={k: v for k, v in {"status": None if all_ else status, "severity": severity, "search": search}.items() if v})
    if json_output:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print("Nothing recorded.")
        return
    table = Table("ID", "Error", "Where", "Count", "Severity", "Last", box=None, header_style="dim")
    for r in rows:
        style = {"critical": "bold red", "high": "red", "medium": "yellow"}.get(r["severity"], "")
        table.add_row(r["id"], escape(r["error_type"]), escape("/".join(r["place"].split("/")[-2:])), str(r["count"]), f"[{style}]{r['severity']}[/{style}]" if style else r["severity"], ago(r["last_seen"]))
    console.print(table)


def load(key: str) -> dict:
    incident = call("GET", f"/incidents/{key}")
    for _ in range(20):  # a new problem is explained within a moment
        if incident["explanation"]:
            return incident
        time.sleep(0.2)
        incident = call("GET", f"/incidents/{key}")
    fail("The explanation is not ready yet. Try again in a moment.")
    return {}


BASIS = {"confirmed": "[green]confirmed by the recorded values[/green]", "likely": "[yellow]likely, but not proven[/yellow]", "unknown": "[red]cause unknown[/red]"}


@app.command()
def explain(key: Key, ai: Annotated[bool, typer.Option("--ai", help="Also ask the configured AI model")] = False, json_output: Json = False) -> None:
    """Explain the cause of a problem."""
    incident = load(key)
    if ai:
        incident["opinion"] = call("POST", f"/incidents/{key}/ask", timeout=130)
    if json_output:
        print(json.dumps(incident, indent=2))
        return
    e = incident["explanation"]
    console.print(f"\n[bold]{escape(incident['error_type'])}[/bold] in {escape(e['place'])}  [dim]{incident['id']}, {incident['count']} times, last {ago(incident['last_seen'])}[/dim]\n")
    console.print(f"{escape(e['summary'])}\n[dim]Basis:[/dim] {BASIS[e['basis']]}\n")
    for n, step in enumerate(e["steps"], 1):
        console.print(f"  {n}. {escape(step['text'])}" + (f" [dim](line {step['line']})[/dim]" if step.get("line") else ""))
        if step.get("code"):
            console.print(f"     [cyan]{escape(step['code'])}[/cyan]")
    console.print("\n[bold]Known facts[/bold]")
    for fact in e["facts"]:
        console.print(f"  - {escape(fact)}")
    console.print(f"\n[bold]What to do[/bold]\n  {escape(e['suggestion'])}")
    if e["patch"]:
        console.print(f"\nThere is a patch: [bold]aidbg fix {incident['id']}[/bold]")
    if o := incident["opinion"]:
        console.print(f"\n[bold]Opinion of {escape(o['model'])}[/bold] [dim](certainty: {o['certainty']})[/dim]\n  {escape(o['summary'])}\n  {escape(o['suggestion'])}")


@app.command()
def fix(key: Key, apply: Annotated[bool, typer.Option("--apply", help="Change the files")] = False, branch: Annotated[bool, typer.Option("--branch", "-b", help="Apply on a new Git branch")] = False,
        ai: Annotated[bool, typer.Option("--ai", help="Use the patch of the AI model")] = False) -> None:
    """Show the suggested patch and test, and apply the patch if you want."""
    incident = load(key)
    project = find_project()
    source = (incident["opinion"] or {}) if ai else incident["explanation"]
    patch = source.get("patch")
    if not patch:
        fail("The AI model has not suggested a patch that fits. Ask it with: aidbg explain --ai" if ai else "There is no safe automatic patch for this problem. See: aidbg explain " + key)
    console.print(Syntax(patch, "diff", background_color="default"))
    if source.get("patch_note"):
        console.print(f"[yellow]Check before you use it:[/yellow] {escape(source['patch_note'])}")
    if test := incident["explanation"].get("test"):
        console.print("\n[bold]A test that repeats the failing call[/bold]")
        console.print(Syntax(test, "python", background_color="default"))
    if not (apply or branch):
        console.print(f"\nApply it with [bold]aidbg fix {incident['id']} --apply[/bold], or on a new branch with [bold]--branch[/bold].")
        return
    if run_git(project, "apply", "--check", "-", stdin=patch).returncode:
        fail("The patch does not fit any more, because the file has changed. Trigger the error again for a new one.")
    if branch:
        name = f"fix/{incident['error_type'].lower()}-{incident['id'].lower()}"
        made = run_git(project, "switch", "-c", name)
        if made.returncode:
            fail(f"The branch could not be created: {made.stderr.strip()}")
        console.print(f"New branch: {name}")
    done = run_git(project, "apply", "-", stdin=patch)
    if done.returncode:
        fail(done.stderr.strip())
    console.print("[green]Applied.[/green] Nothing is committed: check it with git diff.")


def _status(key: str, status: str) -> None:
    call("PATCH", f"/incidents/{key}", json={"status": status})
    console.print(f"{key.upper()} is now {status}.")


@app.command()
def resolve(key: Key) -> None:
    """Mark a problem as solved. It opens again if the error comes back."""
    _status(key, "resolved")


@app.command()
def ignore(key: Key) -> None:
    """Hide a problem. It is still counted."""
    _status(key, "ignored")


@app.command("open")
def reopen(key: Key) -> None:
    """Open a solved or ignored problem again."""
    _status(key, "open")


@app.command()
def trace(key: Key, all_: Annotated[bool, typer.Option("--all", "-a", help="Also the frames of libraries")] = False) -> None:
    """Show the calls and the recorded values."""
    frames = (load(key)["event"] or {}).get("frames", [])
    for f in frames:
        if not (f["own"] or all_):
            continue
        console.print(f"[bold]{escape(f['function'])}[/bold] [dim]{escape(f['filename'])}:{f['lineno']}[/dim]\n  [cyan]{escape(f['code'])}[/cyan]", soft_wrap=True)
        for name, value in (f.get("locals") or {}).items():
            console.print(f"    {escape(name)} = {escape(json.dumps(value, ensure_ascii=False)[:200])}", soft_wrap=True)


@app.command()
def logs(key: Key) -> None:
    """Show what happened before the error."""
    crumbs = (load(key)["event"] or {}).get("breadcrumbs", [])
    if not crumbs:
        console.print("Nothing was recorded before the error.")
    for c in crumbs:
        moment = time.strftime("%H:%M:%S", time.localtime(c.get("time") or 0))
        console.print(f"[dim]{moment} {escape(str(c.get('category', '')))}[/dim] {escape(str(c.get('message', '')))}", soft_wrap=True)


def markdown(incident: dict) -> str:
    e, o = incident["explanation"], incident["opinion"]

    def block(kind: str, text: str) -> str:
        fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
        return f"{fence}{kind}\n{text.rstrip()}\n{fence}\n"
    when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))  # noqa: E731
    parts = [f"# {incident['error_type']} in {e['place']}\n", f"| | |\n|---|---|\n| Incident | {incident['id']} |\n| Service | {incident['service']} |\n| Severity | {incident['severity']} |\n| Status | {incident['status']} |\n| Seen | {incident['count']} times, from {when(incident['first_seen'])} to {when(incident['last_seen'])} |\n",
             f"## Cause\n\n{e['summary']}\n\nBasis: {e['basis']}\n", "## Course of events\n\n" + "\n".join(f"{n}. {s['text']}" + (f" (line {s['line']})" if s.get("line") else "") for n, s in enumerate(e["steps"], 1)) + "\n",
             "## Facts\n\n" + "\n".join(f"- {f}" for f in e["facts"]) + "\n", f"## What to do\n\n{e['suggestion']}\n"]
    if e["patch"]:
        parts.append(f"## Suggested patch\n\n{e['patch_note']}\n\n" + block("diff", e["patch"]))
    if e["test"]:
        parts.append("## Test\n\n" + block("python", e["test"]))
    if o:
        parts.append(f"## Opinion of {o['model']}\n\nCertainty: {o['certainty']}\n\n{o['summary']}\n\n{o['suggestion']}\n")
    if incident["note"]:
        parts.append(f"## Notes\n\n{incident['note']}\n")
    return "\n".join(parts)


@app.command()
def export(key: Key, output: Annotated[Optional[Path], typer.Option("--output", "-o", help="A .md or .json file")] = None) -> None:
    """Write a report about a problem."""
    incident = load(key)
    path = output or Path(f"incident-{incident['id']}.md")
    path.write_text(json.dumps(incident, indent=2) if path.suffix == ".json" else markdown(incident), encoding="utf-8")
    console.print(f"Written: {escape(str(path))}")


@app.command()
def status() -> None:
    """Show whether the server runs, and what is open."""
    project = find_project()
    url = server_url(project)
    if not health(url):
        console.print(f"Not running ({url}). Start it with [bold]aidbg up[/bold].")
        raise typer.Exit(1)
    o = call("GET", "/overview")
    console.print(f"[green]Running:[/green] {url}\nProject {escape(o['project'])}: {o['open']} open, {o['critical']} critical, {o['resolved']} resolved, {sum(o['day'])} errors in 24 hours")


@app.command()
def doctor() -> None:
    """Check the setup."""
    for check in call("GET", "/doctor")["checks"]:
        console.print(f"{'[green]ok[/green]' if check['ok'] else '[yellow]--[/yellow]'}  {check['name']}: {escape(check['details'])}")


@app.command()
def version() -> None:
    """Show the version."""
    console.print(__version__)


if __name__ == "__main__":
    app()
