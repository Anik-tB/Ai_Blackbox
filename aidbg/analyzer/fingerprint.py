"""Decides which reports are the same problem."""

from __future__ import annotations

import hashlib
import re

_CHANGING = [
    (re.compile(r"0x[0-9a-fA-F]+"), "ADDR"),
    (re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"), "UUID"),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "HEX"),
    (re.compile(r"\d+(?:\.\d+)?"), "N"),
]


def normalize_message(message: str) -> str:
    for pattern, replacement in _CHANGING:
        message = pattern.sub(replacement, message)
    return " ".join(message.split())[:300]


def _place(frame: dict) -> str:
    return "/".join(str(frame.get("filename", "")).replace("\\", "/").split("/")[-2:]) + ":" + str(frame.get("function", ""))


def compute_fingerprint(event: dict) -> str:
    """Same service, same kind of error, same own functions. Line numbers and changing values do not count.

    The message only counts when no own code is known, because it often contains the input of a user.
    """
    frames = event.get("frames") or []
    own = [_place(f) for f in frames if f.get("own")]
    # Recursion repeats functions, a different depth is still the same problem
    places = list(dict.fromkeys(own))[-6:]
    parts = [str((event.get("tags") or {}).get("service", "")), str(event.get("error_type", "")), *places]
    if not own:
        parts.append(normalize_message(str(event.get("error_message", ""))))
    elif own:
        # Two different mistakes in one function: the failing code tells them apart
        parts.append(" ".join(str([f for f in frames if f.get("own")][-1].get("code", "")).split()))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:8].upper()


def severity(event: dict, count: int, last_hour: int) -> str:
    """Based on what happened, not on the name of the error alone."""
    fatal = event.get("error_type") in ("MemoryError", "SystemError", "RecursionError")
    if fatal or last_hour >= 100:
        return "critical"
    if event.get("request") or last_hour >= 10:  # a user was waiting for an answer
        return "high"
    return "medium" if count > 1 else "low"
