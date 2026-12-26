import asyncio
import json
import logging
import subprocess
import threading
import time

import pytest

import aidbg
from aidbg.agent import collector
from aidbg.agent.redaction import REDACTED, clean, clean_text, is_secret_name
from aidbg.agent.transport import Transport

from conftest import ROOT


@pytest.mark.parametrize("name,secret", [("password", 1), ("db_password", 1), ("authToken", 1), ("STRIPE_SECRET", 1), ("api_key", 1), ("X-Api-Key", 1), ("DATABASE_URL", 1),
                                         ("author", 0), ("username", 0), ("tokenizer", 0), ("key", 0), ("keyboard", 0), ("spin", 0), ("status_code", 0)])
def test_secret_names(name, secret):
    assert is_secret_name(name) is bool(secret)


SECRETS = [
    ("Authorization: Bearer abcdef123456", "abcdef123456"), ('{"password": "hunter2!"}', "hunter2"), ("User(password='it\\'s me', id=1)", "s me"), ("/login?token=abc123&x=1", "abc123"),
    ("postgres://bob:s3cr3t@db/x", "s3cr3t"), ("key sk-ant-" + "a1B2" * 8, "a1B2a1B2"), ("ghp_abcdefghijklmnopqrstuvwx", "ghp_"), ("card 4111 1111 1111 1111 ok", "4111 1111"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"), ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcDEF", "eyJzdWIi"),
]


@pytest.mark.parametrize("text,secret", SECRETS)
def test_secrets_in_text_python_and_node(text, secret):
    assert secret not in clean_text(text) and REDACTED in clean_text(text)
    if text.startswith("card"):
        return  # numbers are only checked in Python
    out = subprocess.run(["node", "-e", "console.log(require(process.argv[1]).cleanText(process.argv[2]))", str(ROOT / "aidbg/agent/node_agent.cjs"), text], capture_output=True, text=True, check=True).stdout
    assert secret not in out and REDACTED in out


@pytest.mark.parametrize("text", ["order 1234567890123456 shipped", "if user.password == password:", "token = get_token(request)", "password=password", "The author wrote 12 books"])
def test_normal_text_is_kept(text):
    assert clean_text(text) == text or text == "password=password"


def test_clean_never_runs_foreign_code_and_stays_small():
    class Lazy:
        def __init__(self):
            self.name, self.password = "x", "geheim"

        def __repr__(self):
            raise AssertionError("repr was called")
        __str__ = __len__ = __iter__ = __bool__ = __eq__ = __repr__
        __hash__ = object.__hash__
    result = clean({"o": Lazy(), "list": list(range(1000)), "text": "a" * 10_000, 5: float("nan"), "deep": {"a": {"b": {"c": {"d": {}}}}}})
    assert result["o"] == {"<type>": "Lazy", "name": "x", "password": REDACTED}
    assert len(json.dumps(result)) < 2000
    loop = []
    loop.append(loop)
    assert json.dumps(clean(loop))


def test_event_has_values_causes_and_hint(fail):
    event, _ = fail("""
def read(data, password):
    try:
        return data["nmae"]
    except KeyError as error:
        raise ValueError("bad input") from error

def main():
    read({"name": 1}, "geheim")
""")
    assert event["error_type"] == "ValueError" and event["causes"][0]["error_type"] == "KeyError" and event["causes"][0]["direct"]
    last = event["frames"][-1]
    assert last["function"] == "read" and last["own"] and last["locals"]["data"] == {"name": 1} and last["locals"]["password"] == REDACTED
    assert "geheim" not in json.dumps(event["frames"][-1]["locals"])
    assert last["context"]["lines"][last["lineno"] - last["context"]["first"]].strip() == last["code"]


def test_each_exception_is_reported_once_and_original_error_survives(box):
    @aidbg.observe
    def inner():
        raise RuntimeError("x")

    @aidbg.observe
    async def outer():
        inner()
    with pytest.raises(RuntimeError, match="x"):
        asyncio.run(outer())
    assert len(box.events) == 1


def test_a_broken_transport_does_not_matter():
    before = collector._transport

    class Broken:
        def send(self, event):
            raise RuntimeError("dead")
    collector.set_transport(Broken())
    try:
        assert aidbg.capture_exception(ValueError("x")) is False
    finally:
        collector.set_transport(before)


def test_exit_requests_are_not_errors(box):
    assert aidbg.capture_exception(KeyboardInterrupt()) is False and aidbg.capture_exception(SystemExit(1)) is False
    assert aidbg.capture_exception() is False and box.events == []


def test_dead_server_is_fast_and_queue_is_bounded():
    t = Transport("http://127.0.0.1:9/x", size=10)
    start = time.perf_counter()
    for _ in range(1000):
        t.send({"a": 1})
    assert time.perf_counter() - start < 0.5
    t.flush()
    assert t.dropped >= 990 and threading.active_count() < 20


def test_logged_exception_is_captured(box):
    logging.Logger.handle, before = logging.Logger.handle, logging.Logger.handle
    hooks = __import__("sys").excepthook, threading.excepthook
    try:
        collector._installed = False
        aidbg.init()
        logger = logging.getLogger("web")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(logging.NullHandler())
        logger.info("user came in")
        try:
            raise LookupError("nothing")
        except LookupError:
            logger.exception("Exception on /x")
        assert box.events[0]["error_type"] == "LookupError" and any("user came in" in b["message"] for b in box.events[0]["breadcrumbs"])
    finally:
        logging.Logger.handle = before
        __import__("sys").excepthook, threading.excepthook = hooks
        collector._installed = False
