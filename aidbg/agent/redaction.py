"""Removes secrets before anything leaves the watched program."""

from __future__ import annotations

import os
import re
from typing import Any

REDACTED = "[REDACTED]"

# Compared with whole words: "auth_token" has the word token, "author" does not have auth
SECRET_WORDS = {
    "password", "passwd", "passphrase", "passcode", "pwd", "pw", "secret", "secrets", "token", "tokens", "auth", "authorization",
    "cookie", "cookies", "session", "sessionid", "csrf", "jwt", "bearer", "credential", "credentials", "cvv", "cvc", "ssn", "otp", "pin", "dsn",
    "apikey", "privkey", "signature",
}
SECRET_PAIRS = {("api", "key"), ("private", "key"), ("access", "key"), ("secret", "key"), ("signing", "key"), ("encryption", "key"),
                ("credit", "card"), ("card", "number"), ("connection", "string"), ("database", "url"), ("db", "url")}
EXTRA = {w.strip().lower() for w in os.environ.get("AIDBG_REDACT", "").split(",") if w.strip()}

_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_NAME = r"[\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)[\w-]*"
_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), REDACTED),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/]{6,}=*", re.I), rf"\1 {REDACTED}"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), REDACTED),
    (re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}|\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}|\bglpat-[\w-]{16,}"), REDACTED),
    # user:password@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(@)", re.I), rf"\1{REDACTED}\2"),
    # "password": "x", password='x', token=x&...
    (re.compile(rf"""(?<![\w-])(["']?{_NAME}["']?\s*(?::|=(?!=))\s*[rbuf]?)(["'])(?:\\.|(?!\2).)*\2""", re.I), rf"\1\2{REDACTED}\2"),
    (re.compile(rf"""(?<![\w-])({_NAME}=)(?![=\s"'\[])[^\s&;,"')]+(?!\()(?=[\s&;,"')]|\Z)""", re.I), rf"\1{REDACTED}"),
]
_DIGITS = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
SIMPLE = {"datetime", "date", "time", "timedelta", "Decimal", "UUID", "PosixPath", "WindowsPath", "Fraction", "complex", "range"}


def is_secret_name(name: str) -> bool:
    words = [w.lower() for w in _WORDS.findall(name)]
    if any(w in SECRET_WORDS or w in EXTRA for w in words) or name.lower() in EXTRA:
        return True
    return any(pair in SECRET_PAIRS for pair in zip(words, words[1:]))


def _card(match: re.Match) -> str:
    """Only hides numbers with the check digit of a card, not every long number."""
    digits = [int(c) for c in match.group() if c.isdigit()][::-1]
    total = sum(d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits))
    return REDACTED if total % 10 == 0 and len(set(digits)) > 1 else match.group()


def clean_text(text: str, limit: int = 2000) -> str:
    if len(text) > limit * 4:
        text = text[: limit * 4]
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    text = _DIGITS.sub(_card, text)
    return text if len(text) <= limit else text[:limit] + "... (cut)"


def clean(value: Any, depth: int = 4, limit: int = 300) -> Any:
    """A small copy of a value that is safe to send. It never runs code of the watched program."""
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is float:
        if kind is float and value != value or value in (float("inf"), float("-inf")):
            return repr(value)
        return value if kind is not int or -(2 ** 53) < value < 2 ** 53 else clean_text(str(value) if value.bit_length() < 4000 else "(huge number)", limit)
    if isinstance(value, str):
        return clean_text(str.__str__(value), limit)
    if isinstance(value, (bytes, bytearray)):
        return f"({len(value)} bytes)"
    if depth <= 0:
        return f"<{kind.__name__}>"
    if kind.__module__ == "builtins" or isinstance(value, (dict, list, tuple)) and kind.__iter__ in (dict.__iter__, list.__iter__, tuple.__iter__):
        if isinstance(value, dict):
            result = {}
            for i, (k, v) in enumerate(list(dict.items(value))):
                if i == 40:
                    result["..."] = f"{len(value) - 40} more"
                    break
                name = clean_text(k, 100) if isinstance(k, str) else str(clean(k, 1))
                result[name] = REDACTED if isinstance(k, str) and is_secret_name(k) else clean(v, depth - 1, limit)
            return result
        if isinstance(value, (list, tuple, set, frozenset)):
            items = [clean(v, depth - 1, limit) for _, v in zip(range(20), value)]
            return items + ([f"... {len(value) - 20} more"] if len(value) > 20 else [])
    if kind.__name__ in SIMPLE and kind.__module__.split(".")[0] in ("datetime", "decimal", "uuid", "pathlib", "fractions", "builtins"):
        return clean_text(str(value), limit)
    if isinstance(value, BaseException):
        return f"<{kind.__name__}>"
    # The repr of a foreign object can be slow, load data or show secrets, so read its plain fields instead
    fields = getattr(value, "__dict__", None)
    if type(fields) is dict and fields and depth > 1:
        shown = {k: v for k, v in list(fields.items())[:12] if isinstance(k, str) and not k.startswith("_")}
        return {"<type>": kind.__name__, **clean(shown, depth - 2, limit)} if shown else f"<{kind.__name__}>"
    return f"<{kind.__name__}>"
