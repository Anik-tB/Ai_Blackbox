"""The server: takes reports, explains them, and shows the dashboard."""

import asyncio
import hmac
import logging
import os
import platform
import queue
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from aidbg import __version__
from aidbg.agent.redaction import clean, clean_text
from aidbg.analyzer.explain import Source, explain
from aidbg.analyzer.git import line_history, patch_applies
from aidbg.server.ai import AiProblem, ask, make_report, problem_with
from aidbg.server.config import Settings
from aidbg.server.store import Store

log = logging.getLogger("aidbg")
WEB = Path(__file__).resolve().parent.parent / "web"
CODE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
MAX_REPORT = 1_000_000
LOCAL = {"127.0.0.1", "localhost", "::1"}

Text = Annotated[str, Field(max_length=20_000)]


class Frame(BaseModel):
    model_config = ConfigDict(extra="ignore")
    filename: Annotated[str, Field(max_length=1000)] = ""
    lineno: Annotated[int, Field(ge=0, le=10_000_000)] = 0
    column: int | None = None
    function: Annotated[str, Field(max_length=300)] = ""
    own: bool = False
    code: Text = ""
    context: dict[str, Any] | None = None
    locals: dict[str, Any] = {}
    arguments: list[str] = []


class Report(BaseModel):
    model_config = ConfigDict(extra="ignore")
    error_type: Annotated[str, Field(min_length=1, max_length=200)]
    error_message: Text = ""
    frames: Annotated[list[Frame], Field(max_length=100)] = []
    causes: Annotated[list[dict[str, Any]], Field(max_length=10)] = []
    hint: dict[str, Any] = {}
    request: dict[str, Any] | None = None
    breadcrumbs: Annotated[list[dict[str, Any]], Field(max_length=100)] = []
    tags: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    system: dict[str, Any] = {}

    def safe(self) -> dict:
        """Redacts again: other programs can send reports too."""
        data = self.model_dump()
        for key in ("request", "tags", "extra", "system", "hint"):
            data[key] = clean(data[key], 6, 2000)
        data["breadcrumbs"] = [clean(b, 5, 1000) for b in data["breadcrumbs"]]
        data["causes"] = [{"error_type": str(c.get("error_type", "Error"))[:200], "error_message": clean_text(str(c.get("error_message", ""))), "direct": bool(c.get("direct")), "place": c.get("place") and str(c["place"])[:1000]} for c in data["causes"]]
        data["error_message"] = clean_text(data["error_message"])
        for f in data["frames"]:
            f["code"], f["locals"] = clean_text(f["code"], 400), clean(f["locals"], 5)
            if f["context"]:
                lines = f["context"].get("lines")
                first = f["context"].get("first")
                f["context"] = {"first": first if isinstance(first, int) else 1, "lines": [clean_text(str(line), 300) for line in lines[:20]]} if isinstance(lines, list) else None
        return data


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["open", "resolved", "ignored"] | None = None
    note: Annotated[str, Field(max_length=5000)] | None = None


class Service:
    def __init__(self, settings: Settings) -> None:
        self.settings, self.store = settings, Store(settings.database_url)
        self.work: queue.Queue = queue.Queue()
        self.notify = lambda: None
        threading.Thread(target=self._run, daemon=True, name="analysis").start()

    def read(self, filename: str) -> tuple[Path, str, str] | None:
        """Only source files inside the project. A report must not be able to ask for any other file."""
        try:
            path = Path(filename) if os.path.isabs(filename) else self.settings.project / filename
            path = path.resolve()
            relative = path.relative_to(self.settings.project)
            if path.suffix not in CODE or not path.is_file() or path.stat().st_size > 2_000_000 or any(p.startswith(".") or p == "node_modules" for p in relative.parts):
                return None
            with open(path, encoding="utf-8", newline="") as file:
                return path, file.read(), relative.as_posix()
        except (ValueError, OSError):
            return None

    def _run(self) -> None:
        while True:
            key = self.work.get()
            try:
                self.analyse(key)
                if self.settings.ai_auto and not problem_with(self.settings):
                    self.ask(key)
            except AiProblem as error:
                log.warning("%s", error)
            except Exception:
                log.exception("The analysis of %s failed", key)
            finally:
                self.work.task_done()
                self.notify()

    def _incident(self, key: str) -> dict:
        incident = self.store.get(key.upper())
        if not incident:
            raise HTTPException(404, f"There is no incident {key}.")
        return incident

    def analyse(self, key: str) -> dict:
        incident = self._incident(key)
        event = incident["event"]
        own = [f for f in event["frames"] if f["own"]]
        opened = self.read(own[-1]["filename"]) if own else None
        changes = line_history(self.settings.project, opened[2], own[-1]["lineno"]) if opened else []
        result = explain(event, self.read, changes)
        if result["patch"] and not patch_applies(self.settings.project, result["patch"]):
            result["patch"] = None
        result["changes"] = changes
        self.store.change(incident["id"], explanation=result)
        return result

    def ask(self, key: str) -> dict:
        incident = self._incident(key)
        own = [f for f in (incident["event"] or {}).get("frames", []) if f["own"]]
        opened = self.read(own[-1]["filename"]) if own else None
        code = None
        if opened:
            source = Source(opened[0], opened[1])
            function = source.function(own[-1]["lineno"])
            first, last = (function.lineno, function.end_lineno) if function else (max(1, own[-1]["lineno"] - 40), own[-1]["lineno"] + 40)
            code = f"{opened[2]}, from line {first}:\n" + clean_text("".join(source.lines[first - 1:last]), 20_000)
        opinion = ask(self.settings, make_report(incident, code))
        if opinion["patch"]:
            opinion["patch"] = opinion["patch"].rstrip("\n") + "\n"
            opinion["patch_dropped"] = not patch_applies(self.settings.project, opinion["patch"])
            if opinion["patch_dropped"]:
                opinion["patch"] = None
        self.store.change(incident["id"], opinion=opinion)
        return opinion


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.load()
    if settings.host not in LOCAL and not settings.token:
        raise SystemExit("Reports can contain private data: set AIDBG_TOKEN before you open the server to other computers.")
    sockets: set[WebSocket] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        service = app.state.service = await asyncio.to_thread(Service, settings)
        loop, changed = asyncio.get_running_loop(), asyncio.Event()

        def notify() -> None:
            try:
                loop.call_soon_threadsafe(changed.set)
            except RuntimeError:  # the server is stopping
                pass
        service.notify = notify

        async def tell() -> None:
            while True:
                await changed.wait()
                changed.clear()
                for socket in list(sockets):
                    try:
                        await asyncio.wait_for(socket.send_json({"type": "changed"}), 2)
                    except Exception:
                        sockets.discard(socket)
                await asyncio.sleep(0.5)
        task = asyncio.create_task(tell())
        yield
        task.cancel()
        service.store.engine.dispose()

    app = FastAPI(title="aidbg", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")

    def refuse(connection: Any) -> tuple[int, str] | None:
        origin, host = connection.headers.get("origin"), connection.headers.get("host", "")
        if origin and urlparse(origin).netloc != host:
            return 403, "Another web page may not use this server."
        if settings.token:
            given = connection.headers.get("x-aidbg-token") or connection.cookies.get("aidbg_token") or ""
            return None if hmac.compare_digest(given.encode(), settings.token.encode()) else (401, "The token is missing or wrong.")
        # Without a token only this computer may ask, and only under its own name
        name = urlparse(f"//{host}").hostname or ""
        client = connection.client.host if connection.client else ""
        return None if name in LOCAL and client in LOCAL else (401, "Without AIDBG_TOKEN the server only answers this computer.")

    def guard(request: Request) -> Service:
        if reason := refuse(request):
            raise HTTPException(*reason)
        return request.app.state.service
    S = Annotated[Service, Depends(guard)]

    @app.middleware("http")
    async def headers(request: Request, call_next):
        if int(request.headers.get("content-length") or 0) > MAX_REPORT:
            return JSONResponse({"detail": "The report is too large."}, 413)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/api/v1/health")
    def health():
        return {"ok": True, "app": "aidbg", "version": __version__, "pid": os.getpid(), "token_needed": bool(settings.token)}

    @app.get("/api/v1/doctor")
    def doctor(s: S):
        ai = problem_with(settings)
        return {"checks": [
            {"name": "Server", "ok": True, "details": f"version {__version__}, Python {platform.python_version()}"},
            {"name": "Database", "ok": True, "details": s.store.kind},
            {"name": "Project", "ok": settings.project.is_dir(), "details": str(settings.project)},
            {"name": "Git history", "ok": (settings.project / ".git").exists(), "details": "found" if (settings.project / ".git").exists() else "this folder is not the root of a Git repository"},
            {"name": "AI model (optional)", "ok": ai is None, "details": ai or f"{settings.ai_provider} is configured"}]}

    @app.post("/api/v1/ingest", status_code=202)
    def ingest(report: Report, s: S):
        result = s.store.add(report.safe())
        if result.pop("analyse"):
            s.work.put(result["incident"])
        s.notify()
        return result

    @app.get("/api/v1/overview")
    def overview(s: S):
        return {**s.store.overview(), "project": settings.project.name, "ai": problem_with(settings) is None, "version": __version__}

    @app.get("/api/v1/incidents")
    def list_incidents(s: S, status: Literal["open", "resolved", "ignored"] | None = None, service: str | None = None, severity: Literal["critical", "high", "medium", "low"] | None = None,
                       search: Annotated[str | None, Query(max_length=200)] = None, limit: Annotated[int, Query(ge=1, le=500)] = 100):
        return s.store.list(status, service, severity, search, limit)

    @app.get("/api/v1/incidents/{key}")
    def get_incident(key: str, s: S):
        return s._incident(key)

    @app.patch("/api/v1/incidents/{key}")
    def change_incident(key: str, change: Change, s: S):
        s._incident(key)
        if values := change.model_dump(exclude_none=True):
            s.store.change(key.upper(), **values)
            s.notify()
        return s._incident(key)

    @app.delete("/api/v1/incidents/{key}", status_code=204)
    def delete_incident(key: str, s: S):
        if not s.store.delete(key.upper()):
            raise HTTPException(404, f"There is no incident {key}.")
        s.notify()

    @app.post("/api/v1/incidents/{key}/analyse")
    def analyse_again(key: str, s: S):
        return s.analyse(key)

    @app.post("/api/v1/incidents/{key}/ask")
    def ask_model(key: str, s: S):
        try:
            return s.ask(key)
        except AiProblem as error:
            raise HTTPException(502, str(error)) from error

    @app.websocket("/ws")
    async def websocket(socket: WebSocket):
        if refuse(socket):
            await socket.close(4401)
            return
        await socket.accept()
        sockets.add(socket)
        try:
            while True:
                await socket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            sockets.discard(socket)

    @app.get("/{path:path}", include_in_schema=False)
    def page(path: str):
        if path.startswith("api/"):
            raise HTTPException(404, "Not found")
        return FileResponse(WEB / (path if path in ("app.js", "style.css", "icon.svg") else "index.html"), headers={"Cache-Control": "no-cache"})

    return app


def main() -> None:
    import uvicorn
    settings = Settings.load()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("aidbg %s for %s, started %s", __version__, settings.project, time.strftime("%F %T"))
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
