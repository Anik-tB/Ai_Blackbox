"""Sends reports in the background. A dead server never slows the watched program."""

from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
import urllib.request

DEFAULT_ENDPOINT = "http://127.0.0.1:8765/api/v1/ingest"


class Transport:
    def __init__(self, endpoint: str | None = None, token: str | None = None, timeout: float = 2.0, size: int = 100) -> None:
        self.endpoint = endpoint or os.environ.get("AIDBG_ENDPOINT") or DEFAULT_ENDPOINT
        self.token = token or os.environ.get("AIDBG_TOKEN", "")
        self.timeout, self.dropped, self.sent = timeout, 0, 0
        self._queue: queue.Queue = queue.Queue(size)
        self._failures, self._retry_at = 0, 0.0
        self._pid = None
        self._lock = threading.Lock()
        # Proxies from the environment must not see local reports
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        atexit.register(self.flush)

    def _start(self) -> None:
        with self._lock:
            if self._pid != os.getpid():  # also after a fork, where the thread is gone
                if self._pid is not None:
                    self._queue = queue.Queue(self._queue.maxsize)
                self._pid = os.getpid()
                threading.Thread(target=self._run, args=(self._queue,), daemon=True, name="aidbg").start()

    def send(self, event: dict) -> bool:
        try:
            self._start()
            self._queue.put_nowait(event)
            return True
        except Exception:  # the queue is full, or no thread can start any more
            self.dropped += 1
            return False

    def _run(self, events: queue.Queue) -> None:
        while True:
            event = events.get()
            try:
                if time.monotonic() < self._retry_at:
                    self.dropped += 1
                    continue
                self._post(event)
                self._failures = 0
                self.sent += 1
            except Exception:
                self.dropped += 1
                self._failures += 1
                if self._failures >= 3:
                    self._retry_at = time.monotonic() + 10
            finally:
                events.task_done()

    def _post(self, event: dict) -> None:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-Aidbg-Token"] = self.token
        request = urllib.request.Request(self.endpoint, json.dumps(event, default=str).encode(), headers)
        self._opener.open(request, timeout=self.timeout).close()

    def flush(self, timeout: float = 2.5) -> bool:
        """Waits until every report is sent, not only until the queue looks empty."""
        end = time.monotonic() + timeout
        events = self._queue
        if self._pid != os.getpid():
            return True
        while events.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.01)
        return not events.unfinished_tasks
