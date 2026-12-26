"""Notices exceptions and describes them.

It listens in three places: exceptions that end the program or a thread, and
exceptions that are logged. The last one covers web frameworks, which catch
the exceptions of a request and write them to the log.
"""

from __future__ import annotations

import asyncio
import contextvars
import difflib
import functools
import linecache
import logging
import os
import platform
import sys
import sysconfig
import threading
import time
from collections import deque
from typing import Any, Callable
from urllib.parse import parse_qsl

from aidbg.agent.redaction import clean, clean_text, is_secret_name
from aidbg.agent.transport import Transport

MAX_FRAMES = 40
_LIBRARIES = tuple({os.path.realpath(p) + os.sep for p in (sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"),
                                                          sysconfig.get_path("purelib"), sysconfig.get_path("platlib"), os.path.dirname(os.__file__)) if p})
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep
_AGENT = tuple(os.path.join(_HERE, name) for name in ("agent" + os.sep, "__init__.py"))

_tags: dict[str, Any] = {}
_shared: deque = deque(maxlen=50)
_crumbs: contextvars.ContextVar[deque | None] = contextvars.ContextVar("aidbg_breadcrumbs", default=None)
_transport: Transport | None = None
_installed = False
_busy = threading.local()


def transport() -> Transport:
    global _transport
    if _transport is None:
        _transport = Transport()
    return _transport


def set_transport(new: Any) -> None:
    global _transport
    _transport = new


def set_tag(name: str, value: Any) -> None:
    _tags[str(name)] = clean(value)


def add_breadcrumb(message: str, category: str = "custom", level: str = "info", data: dict | None = None) -> None:
    """Remembers a step, so that a later report can show what happened before."""
    try:
        crumbs = _crumbs.get()
        (_shared if crumbs is None else crumbs).append(
            {"time": time.time(), "category": category, "level": level, "message": clean_text(str(message), 300), "data": clean(data) if data else {}})
    except Exception:
        pass


def _is_own(filename: str) -> bool:
    """True for the code of the project, false for Python itself and installed packages."""
    if filename.startswith("<") or "site-packages" in filename or "dist-packages" in filename:
        return False
    return not os.path.realpath(filename).startswith(_LIBRARIES)


def _frames(tb: Any) -> list[dict]:
    raw = []
    while tb is not None:
        if not tb.tb_frame.f_code.co_filename.startswith(_AGENT):
            raw.append((tb.tb_frame, tb.tb_lineno))
        tb = tb.tb_next
    if len(raw) > MAX_FRAMES:  # endless recursion: the beginning and the end tell enough
        raw = raw[:10] + raw[-(MAX_FRAMES - 10):]
    result = []
    for frame, line in raw:
        code = frame.f_code
        filename = os.path.abspath(code.co_filename) if not code.co_filename.startswith("<") else code.co_filename
        own = _is_own(filename)
        entry = {"filename": filename, "lineno": line, "function": code.co_name, "own": own,
                 "code": clean_text(linecache.getline(code.co_filename, line, frame.f_globals).strip(), 400)}
        if own:
            first = max(1, line - 4)
            entry["context"] = {"first": first, "lines": [clean_text(linecache.getline(code.co_filename, n, frame.f_globals).rstrip("\n"), 300) for n in range(first, line + 5)]}
            while entry["context"]["lines"] and not entry["context"]["lines"][-1]:
                entry["context"]["lines"].pop()
            entry["locals"] = {k: "[REDACTED]" if is_secret_name(k) else clean(v, 3) for k, v in list(frame.f_locals.items())[:30] if not k.startswith("__")}
            entry["arguments"] = list(code.co_varnames[: code.co_argcount + code.co_kwonlyargcount])
        result.append(entry)
    return result


def _request(tb: Any) -> dict | None:
    """The web request that was handled, read from the frames of the ASGI or WSGI server."""
    while tb is not None:
        values = tb.tb_frame.f_locals
        scope, environ = values.get("scope"), values.get("environ")
        if isinstance(scope, dict) and scope.get("type") == "http":
            headers = {k.decode("latin1"): v.decode("latin1") for k, v in scope.get("headers") or []}
            return _describe_request(scope.get("method"), scope.get("path"), (scope.get("query_string") or b"").decode("latin1"), headers)
        if isinstance(environ, dict) and "REQUEST_METHOD" in environ:
            headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_") and isinstance(v, str)}
            return _describe_request(environ["REQUEST_METHOD"], environ.get("PATH_INFO"), environ.get("QUERY_STRING", ""), headers)
        tb = tb.tb_next
    return None


def _describe_request(method: Any, path: Any, query: str, headers: dict) -> dict:
    return {"method": method, "path": clean_text(str(path), 300), "query": clean(dict(parse_qsl(query))), "headers": clean(headers)}


def _hint(error: BaseException, frame: Any) -> dict:
    """Facts that only the living program knows: what the object was, and which similar name exists."""
    hint: dict[str, Any] = {}
    name = getattr(error, "name", None)
    if isinstance(error, AttributeError) and isinstance(name, str):
        target = getattr(error, "obj", None)
        hint = {"name": name, "object": type(target).__name__}
        if target is not None:
            options = [n for n in dir(type(target)) + list(getattr(target, "__dict__", {})) if not n.startswith("_")]
            hint["similar"] = difflib.get_close_matches(name, options, 1, 0.7)
    elif isinstance(error, NameError) and isinstance(name, str) and frame is not None:
        import builtins
        options = [*frame.f_locals, *frame.f_globals, *dir(builtins)]
        hint = {"name": name, "similar": difflib.get_close_matches(name, options, 1, 0.7), "local": isinstance(error, UnboundLocalError)}
    elif type(error) is KeyError and error.args and isinstance(error.args[0], str) and not is_secret_name(error.args[0]):
        key = error.args[0]
        hint = {"name": key}
        for variable, value in list(frame.f_locals.items()) if frame is not None else []:
            if type(value) is dict and key not in value:
                close = difflib.get_close_matches(key, [k for k in value if isinstance(k, str)], 1, 0.7)
                if close:
                    hint["similar"] = close
                    break
    elif isinstance(error, ImportError):
        hint = {"name": getattr(error, "name", None)}
    return clean(hint)


def _text(error: BaseException) -> str:
    try:
        return clean_text(str(error), 2000)
    except Exception:
        return "(the message could not be read)"


def describe(error: BaseException, extra: dict | None = None) -> dict:
    frames = _frames(error.__traceback__)
    tb, last = error.__traceback__, None
    while tb is not None:
        last, tb = tb.tb_frame, tb.tb_next
    causes, seen, current = [], {id(error)}, error
    while len(causes) < 5:
        following = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if following is None or id(following) in seen:
            break
        seen.add(id(following))
        own = [f for f in _frames(following.__traceback__) if f["own"]]
        causes.append({"error_type": type(following).__name__, "error_message": _text(following), "direct": current.__cause__ is following,
                       "place": f"{own[-1]['filename']}:{own[-1]['lineno']}" if own else None})
        current = following
    crumbs = _crumbs.get()
    return {
        "error_type": type(error).__name__,
        "error_message": _text(error),
        "frames": frames,
        "causes": causes,
        "hint": _hint(error, last),
        "request": _request(error.__traceback__),
        "breadcrumbs": list(_shared if crumbs is None else crumbs),
        "tags": {"service": os.environ.get("AIDBG_SERVICE", "app"), "language": "python", **_tags},
        "extra": clean(extra) if extra else {},
        "system": {"python": platform.python_version(), "os": platform.system(), "pid": os.getpid(), "cwd": os.getcwd(),
                   "command": clean_text(" ".join(sys.argv), 300)},
        "timestamp": time.time(),
    }


def capture_exception(error: BaseException | None = None, extra: dict | None = None) -> bool:
    """Reports an exception, by default the current one. It never raises, and reports each exception once."""
    if getattr(_busy, "on", False):
        return False
    _busy.on = True
    try:
        error = error if error is not None else sys.exc_info()[1]
        if error is None or not isinstance(error, Exception) or getattr(error, "__aidbg_seen__", False):
            return False
        try:
            error.__aidbg_seen__ = True  # type: ignore[attr-defined]
        except Exception:
            pass
        return bool(transport().send(describe(error, extra)))
    except Exception:
        return False
    finally:
        _busy.on = False


def observe(function: Callable) -> Callable:
    """Decorator: reports exceptions of a function and passes them on unchanged."""
    if asyncio.iscoroutinefunction(function):
        @functools.wraps(function)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await function(*args, **kwargs)
            except Exception as error:
                capture_exception(error)
                raise
    else:
        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return function(*args, **kwargs)
            except Exception as error:
                capture_exception(error)
                raise
    return wrapper


class AidbgMiddleware:
    """Optional ASGI middleware: gives every request its own breadcrumbs."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        mark = _crumbs.set(deque(maxlen=50))
        try:
            await self.app(scope, receive, send)
        except Exception as error:
            capture_exception(error)
            raise
        finally:
            _crumbs.reset(mark)


def init(endpoint_url: str | None = None, service_name: str | None = None, environment: str | None = None, token: str | None = None) -> None:
    """Starts watching. Calling it again only changes the settings."""
    global _installed
    if service_name:
        set_tag("service", service_name)
    if environment:
        set_tag("environment", environment)
    if endpoint_url or token:
        set_transport(Transport(endpoint_url, token))
    if _installed:
        return
    _installed = True

    before = sys.excepthook

    def on_exit(kind: type, error: BaseException, tb: Any) -> None:
        capture_exception(error)
        before(kind, error, tb)
    sys.excepthook = on_exit

    before_thread = threading.excepthook

    def on_thread(args: Any) -> None:
        capture_exception(args.exc_value)
        before_thread(args)
    threading.excepthook = on_thread

    handle = logging.Logger.handle

    def on_log(self: logging.Logger, record: logging.LogRecord) -> None:
        try:
            info = record.exc_info
            if record.levelno >= logging.ERROR and isinstance(info, tuple) and info[1] is not None:
                capture_exception(info[1], {"logger": record.name})
            elif record.levelno >= logging.INFO and not getattr(_busy, "on", False):
                add_breadcrumb(record.getMessage(), f"log:{record.name}", record.levelname.lower())
        except Exception:
            pass
        handle(self, record)
    logging.Logger.handle = on_log  # type: ignore[method-assign]
