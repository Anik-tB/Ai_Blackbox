"""Explains an error from the recorded facts and the real source file.

Rules here follow one principle: say only what the report or the code shows.
`basis` tells how sure an explanation is:

  confirmed   the recorded values show the cause
  likely      the code fits, but a value was not recorded
  unknown     only the error itself is known
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from pathlib import Path
from typing import Any, Callable

JS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
NONE_MESSAGE = re.compile(r"'NoneType' object (?:has no attribute '(\w+)'|is not (\w+))")
JS_NULL = re.compile(r"Cannot (read|set) propert(?:y|ies) (?:of (null|undefined) \((?:reading|setting) '([^']+)'\)|'([^']+)' of (null|undefined))")


class Source:
    """A file of the project, with its syntax tree if it is Python."""

    def __init__(self, path: Path, text: str) -> None:
        self.path, self.text, self.lines = path, text, text.splitlines(keepends=True)
        self.tree = None
        if path.suffix == ".py":
            try:
                self.tree = ast.parse(text)
            except (SyntaxError, ValueError):
                pass

    def function(self, line: int) -> Any:
        """The innermost function around a line."""
        best = None
        for node in ast.walk(self.tree) if self.tree else []:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno <= line <= node.end_lineno:
                if best is None or node.lineno > best.lineno:
                    best = node
        return best

    def statement(self, line: int) -> Any:
        """The innermost statement around a line; for `if` and loops only their first part counts."""
        best = None
        for node in ast.walk(self.tree) if self.tree else []:
            if isinstance(node, ast.stmt) and node.lineno <= line <= node.end_lineno and (best is None or node.lineno >= best.lineno):
                best = node
        return best

    def nodes(self, line: int, kind: Any) -> list:
        """Expressions of a kind in the failing statement that touch the failing line."""
        statement = self.statement(line)
        return [n for n in ast.walk(statement) if isinstance(n, kind) and n.lineno <= line <= n.end_lineno] if statement else []

    def last_assignment(self, name: str, line: int) -> int | None:
        scope = self.function(line) or self.tree
        found = [n.lineno for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store) and n.lineno < line]
        return max(found, default=None)

    def replace(self, node: Any, new: str) -> list[str]:
        """The lines of the file with one expression replaced. Columns are counted in bytes."""
        data = self.text.encode()
        starts = [0]
        for part in data.splitlines(keepends=True):
            starts.append(starts[-1] + len(part))
        begin, end = starts[node.lineno - 1] + node.col_offset, starts[node.end_lineno - 1] + node.end_col_offset
        return (data[:begin] + new.encode() + data[end:]).decode().splitlines(keepends=True)

    def insert_before(self, statement: Any, code: list[str]) -> list[str] | None:
        line = self.lines[statement.lineno - 1]
        # An elif, or a second statement behind a semicolon, has no place for a new line before it
        if line[: statement.col_offset].strip() or line.lstrip().startswith("elif"):
            return None
        indent, end = line[: statement.col_offset], "\r\n" if line.endswith("\r\n") else "\n"
        first = min([statement.lineno, *(d.lineno for d in getattr(statement, "decorator_list", []))]) - 1
        return self.lines[:first] + [indent + c + end for c in code] + self.lines[first:]


def make_patch(source: Source, new_lines: list[str] | None, relative: str) -> str | None:
    if not new_lines or new_lines == source.lines:
        return None
    if source.path.suffix == ".py":
        try:
            ast.parse("".join(new_lines))
        except SyntaxError:
            return None
    result = []
    for line in difflib.unified_diff(source.lines, new_lines, f"a/{relative}", f"b/{relative}"):
        result.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(result)


def _value(expression: str, values: dict) -> tuple[bool, Any]:
    """Looks up `a`, `a.b` or `a["b"]` in the recorded values."""
    try:
        node = ast.parse(expression, mode="eval").body
    except SyntaxError:
        return False, None
    path: list = []
    while not isinstance(node, ast.Name):
        if isinstance(node, ast.Attribute):
            path.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            path.append(node.slice.value)
            node = node.value
        else:
            return False, None
    path.append(node.id)
    current: Any = values
    for key in reversed(path):
        if isinstance(current, dict) and isinstance(key, str) and key in current:
            current = current[key]
        elif isinstance(current, list) and isinstance(key, int) and -len(current) <= key < len(current) and len(current) < 20:
            current = current[key]
        else:
            return False, None
    return True, current


def _short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 80 else text[:77] + "..."


class Finding:
    def __init__(self, summary: str, basis: str = "unknown", suggestion: str = "", steps: list | None = None,
                 patch: list[str] | None = None, patch_note: str = "") -> None:
        self.summary, self.basis, self.suggestion, self.steps = summary, basis, suggestion, steps or []
        self.patch, self.patch_note = patch, patch_note


def _python_none(event: dict, frame: dict, source: Source | None) -> Finding | None:
    match = NONE_MESSAGE.search(event["error_message"])
    if not match:
        return None
    attribute, action = match.groups()
    line, values = frame["lineno"], frame.get("locals") or {}
    if not source or not source.tree:
        return Finding(f"Something was None, but the code {'read .' + attribute if attribute else 'used it as if it was ' + action}.", "likely", "Find out which value on this line can be None.")
    kinds = ast.Attribute if attribute else {"subscriptable": ast.Subscript, "callable": ast.Call, "iterable": (ast.For, ast.comprehension, ast.Starred)}.get(action)
    if kinds is None:
        return None
    found = []
    if action == "iterable":
        statement = source.statement(line)
        for n in ast.walk(statement) if statement else []:
            if isinstance(n, (ast.For, ast.comprehension)):
                found.append(n.iter)
    else:
        for n in source.nodes(line, kinds):
            if not attribute or n.attr == attribute:
                found.append(n.func if isinstance(n, ast.Call) else n.value)
    if not found:
        return None
    names = list(dict.fromkeys(ast.unparse(n) for n in found))
    # More than one candidate: the recorded values decide
    none = [n for n in names if _value(n, values) == (True, None)]
    name = none[0] if none else names[0]
    basis = "confirmed" if none else "likely" if len(names) == 1 else "unknown"
    if basis == "unknown":
        return Finding(f"One of {', '.join(names)} was None on this line.", "likely", "Check which of them can be None.")
    use = f"read .{attribute} from it" if attribute else {"subscriptable": "used [ ] on it", "callable": "called it", "iterable": "looped over it"}[action]
    steps = []
    root = name.split(".")[0].split("[")[0]
    origin = source.last_assignment(root, line)
    function = source.function(line)
    parameter = function is not None and root in [a.arg for a in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]]
    if origin:
        code = source.lines[origin - 1].strip()
        steps.append({"text": f"{root} got its value", "line": origin, "code": code})
        cause = f"`{name}` was None because line {origin} (`{code[:100]}`) gave no value" if name == root else f"`{name}` was None"
    elif parameter:
        steps.append({"text": f"{root} came in as an argument of {function.name}()", "line": function.lineno, "code": source.lines[function.lineno - 1].strip()})
        cause = f"`{name}` was None. It is an argument, so the caller of {function.name}() passed it" if name == root else f"`{name}` was None"
    else:
        cause = f"`{name}` was None"
    steps.append({"text": f"The code {use}", "line": line, "code": frame.get("code", "")})

    statement, patch, note = source.statement(line), None, ""
    if statement is not None and isinstance(statement, (ast.If, ast.Return, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.For, ast.With)) and ("(" not in name):
        web = re.search(r"^from (?:fastapi|starlette\.exceptions)\b.*\bHTTPException\b", source.text, re.M)
        if web and event.get("request"):
            guard = [f"if {name} is None:", f'    raise HTTPException(status_code=404, detail="{root.replace("_", " ").capitalize()} not found")']
            note = "Answers with 404 instead of 500. Check that 404 is the right answer here; a login should rather say 401 without telling whether the user exists."
        else:
            guard = [f"if {name} is None:", f'    raise ValueError("{name.replace(chr(34), chr(39))} is missing")']
            note = "Stops with a clear message at the right place. If None is a normal case here, handle it instead of raising."
        patch = source.insert_before(statement, guard)
    return Finding(f"{cause}, and line {line} {use}.", basis,
                   f"Decide what should happen when `{name}` is None, and check it before line {line}." + (f" If it must never be None, fix line {origin}." if origin else ""), steps, patch, note)


def _python_name(event: dict, frame: dict, source: Source | None) -> Finding | None:
    hint = event.get("hint") or {}
    name = hint.get("name")
    if event["error_type"] == "UnboundLocalError" and not name and (m := re.search(r"local variable '(\w+)'", event["error_message"])):
        name = m[1]  # Python itself does not set the name for this error
    if not isinstance(name, str) or event["error_type"] not in ("NameError", "UnboundLocalError", "AttributeError", "KeyError"):
        return None
    similar = (hint.get("similar") or [None])[0]
    line = frame["lineno"]
    if event["error_type"] == "UnboundLocalError":
        return Finding(f"`{name}` is set somewhere in {frame['function']}(), so Python treats it as a local variable, but it had no value yet on line {line}.", "confirmed",
                       f"Give `{name}` a value on every way to line {line}, or declare it `global` or `nonlocal` if the outer one is meant.")
    if event["error_type"] == "KeyError":
        node = None
        for n in source.nodes(line, ast.Subscript) if source and source.tree else []:
            key = n.slice.value if isinstance(n.slice, ast.Constant) else (_value(ast.unparse(n.slice), frame.get("locals") or {})[1])
            if key == name:
                node = n
                break
        where = f"`{ast.unparse(node.value)}`" if node is not None else "The dictionary"
        known = _value(ast.unparse(node.value), frame.get("locals") or {})[1] if node is not None else None
        keys = f" It had: {', '.join(list(known)[:12]) or 'nothing'}." if isinstance(known, dict) and "<type>" not in known else ""
        basis = "confirmed" if keys else "likely"
        if similar and node is not None and isinstance(node.slice, ast.Constant):
            return Finding(f"{where} has no key '{name}'.{keys} It does have '{similar}', which looks like a typing mistake.", basis, f"Use '{similar}'.",
                           patch=source.replace(node.slice, repr(similar)), patch_note="Changes the key to the one that exists.")
        patch = source.replace(node, f"{ast.unparse(node.value)}.get({ast.unparse(node.slice)})") if node is not None and isinstance(node.ctx, ast.Load) else None
        return Finding(f"{where} has no key '{name}'.{keys}", basis, "If the key is optional, use .get() with a default. If it is required, check the input earlier and say what is missing.",
                       patch=patch, patch_note="With .get() a missing key becomes None. Add a default that fits, or the error only moves to a later line.")
    owner = f"{hint.get('object')} has no attribute '{name}'" if event["error_type"] == "AttributeError" else f"The name '{name}' does not exist here"
    if not similar:
        return Finding(f"{owner}.", "confirmed", "Check the spelling, the import, and whether the object has the type you expect.")
    patch = None
    if source and source.tree:
        if event["error_type"] == "NameError":
            nodes = [n for n in source.nodes(line, ast.Name) if n.id == name]
            patch = source.replace(nodes[0], similar) if nodes else None
        else:
            nodes = [n for n in source.nodes(line, ast.Attribute) if n.attr == name]
            patch = source.replace(nodes[0], f"{ast.get_source_segment(source.text, nodes[0].value)}.{similar}") if nodes else None
    return Finding(f"{owner}. '{similar}' does exist, so this looks like a typing mistake.", "confirmed", f"Use '{similar}'.", patch=patch, patch_note="Changes the name to the one that exists.")


def _python_other(event: dict, frame: dict, source: Source | None) -> Finding | None:
    kind, message, line, values = event["error_type"], event["error_message"], frame["lineno"], frame.get("locals") or {}
    if kind == "ZeroDivisionError" and source and source.tree:
        for n in source.nodes(line, ast.BinOp):
            if isinstance(n.op, (ast.Div, ast.FloorDiv, ast.Mod)):
                text = ast.unparse(n.right)
                zero = _value(text, values)
                empty = isinstance(n.right, ast.Call) and ast.unparse(n.right.func) == "len" and n.right.args and _value(ast.unparse(n.right.args[0]), values)
                if zero[0] and zero[1] == 0 or empty and empty[0] and empty[1] in ([], {}, ""):
                    return Finding(f"Line {line} divides by `{text}`, which was 0" + (" because the list was empty." if empty else "."), "confirmed", f"Decide what the result should be when `{text}` is 0, and check it before dividing.")
        return Finding(f"Line {line} divides by something that was 0.", "likely", "Check the divisor before dividing.")
    if kind == "IndexError" and source and source.tree:
        for n in source.nodes(line, ast.Subscript):
            text = ast.unparse(n.value)
            found, value = _value(text, values)
            if found and isinstance(value, list):
                size = len(value) if not (value and isinstance(value[-1], str) and value[-1].startswith("... ")) else None
                index = n.slice.value if isinstance(n.slice, ast.Constant) else _value(ast.unparse(n.slice), values)[1]
                if size is not None and isinstance(index, int) and not -size <= index < size:
                    return Finding(f"`{text}` had {size} element{'s' * (size != 1)}, and line {line} asked for number {index} (counting starts at 0).", "confirmed", f"Check the length of `{text}` first.")
        return Finding(f"Line {line} asked for an element behind the end of a list.", "likely", "Check the length first.")
    if kind in ("ModuleNotFoundError", "ImportError"):
        name = (event.get("hint") or {}).get("name")
        return Finding(f"Python could not find the package '{name}'." if kind == "ModuleNotFoundError" else f"The import failed: {message}", "confirmed",
                       f"Install the package that provides '{name}' in the environment that runs the program, or check the spelling." if kind == "ModuleNotFoundError" else "Check that the installed version has this name, and that two files do not import each other.")
    if kind == "RecursionError":
        return Finding(f"{frame['function']}() kept calling itself until Python stopped it.", "confirmed", "Check the condition that should end the recursion, and that every call comes closer to it.")
    if kind == "FileNotFoundError":
        cwd = (event.get("system") or {}).get("cwd")
        return Finding(f"A file or folder does not exist: {message}.", "confirmed", f"Check the path. Relative paths start at the working directory{', which was ' + cwd if cwd else ''}.")
    if kind == "JSONDecodeError":
        return Finding(f"The text was not valid JSON: {message}.", "confirmed", "Look at what was received. An empty answer or an HTML error page is the usual reason, so check the status of the response first.")
    if kind in ("ConnectionRefusedError", "ConnectError"):
        return Finding("Nothing accepted the connection at that address.", "confirmed", "Check that the other service runs, and the host and port.")
    if isinstance(source, Source) and source.tree and kind == "TypeError" and (m := re.search(r"(\w+)\(\) missing \d+ required (?:positional|keyword-only) arguments?: (.+)", message)):
        return Finding(f"{m[1]}() was called without {m[2]}.", "confirmed", "Pass the missing argument, or give it a default.")
    statement = source.statement(line) if source and source.tree else None
    if isinstance(statement, ast.Raise):
        condition = next((n for n in ast.walk(source.function(line) or source.tree) if isinstance(n, ast.If) and statement in n.body), None)
        why = f" because `{ast.unparse(condition.test)}` was true" if condition is not None else ""
        return Finding(f"The code raised this on purpose on line {line}{why}: {message}", "confirmed", "The check worked. Either avoid the situation earlier, or catch this error where the program can give a useful answer.")
    return None


def _javascript(event: dict, frame: dict, source: Source | None) -> Finding | None:
    message, line = event["error_message"], frame["lineno"]
    match = JS_NULL.search(message)
    if match:
        action, empty, name = match[1], match[2] or match[5], match[3] or match[4]
        code = source.lines[line - 1] if source and line <= len(source.lines) else frame.get("code", "")
        owners = [m for m in re.finditer(rf"([A-Za-z_$][\w$]*(?:\??\.[A-Za-z_$][\w$]*|\[[^\]]*\]|\([^()]*\))*)\.{re.escape(name)}\b", code)]
        column = (frame.get("column") or 0) - 1
        owner = next((m for m in owners if m.start() <= column <= m.end()), owners[0] if len(owners) == 1 else None)
        what = f"`{owner[1]}`" if owner else "A value"
        patch = None
        if owner and action == "read" and source and code[owner.end():owner.end() + 1] != "(" and not re.match(r"\s*(=(?!=)|\+\+|--|[-+*/%]=)", code[owner.end():]):
            changed = code[: owner.end(1)] + "?" + code[owner.end(1):]
            patch = source.lines[: line - 1] + [changed] + source.lines[line:]
        return Finding(f"{what} was {empty}, and line {line} tried to {action} .{name}.", "confirmed" if owner else "likely", f"Find out why {what} can be {empty}, and handle that case before line {line}.",
                       patch=patch, patch_note=f"With ?. the result becomes undefined instead of an error. Make sure the rest of the code can deal with that.")
    if event["error_type"] == "ReferenceError" and (m := re.match(r"(\S+) is not defined", message)):
        return Finding(f"The name '{m[1]}' does not exist here.", "confirmed", "Check the spelling, or whether the import is missing.")
    if m := re.match(r"(.+) is not a function", message):
        return Finding(f"`{m[1]}` was called, but it is not a function.", "confirmed", "Check the spelling, what the import really gives, and whether a value has the type you expect.")
    if m := re.search(r"Cannot find (?:module|package) '([^']+)'", message):
        return Finding(f"Node could not find '{m[1]}'.", "confirmed", "Install it, or check the path of the import.")
    if "ECONNREFUSED" in message:
        return Finding("Nothing accepted the connection at that address.", "confirmed", "Check that the other service runs, and the host and port.")
    return None


def make_test(event: dict, frame: dict, source: Source | None, relative: str) -> str | None:
    """A test that calls the failing function with the recorded arguments, if that is possible."""
    if not source or not source.tree or frame["function"].startswith("<"):
        return None
    function = source.function(frame["lineno"])
    if function not in source.tree.body or isinstance(function, ast.AsyncFunctionDef) or function.decorator_list or function.name != frame["function"]:
        return None
    values, arguments = frame.get("locals") or {}, []
    if function.args.vararg or function.args.kwarg:
        return None
    changed = {n.id for n in ast.walk(function) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    for name in [a.arg for a in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]]:
        # Only plain values that the function did not change, and nothing that was hidden or cut
        text = json.dumps(values.get(name), default=str)
        if name not in values or name in changed or any(mark in text for mark in ("[REDACTED]", "... (cut)", "<", " more\"", "bytes)")):
            return None
        arguments.append((name, values[name]))
    positional = len(function.args.posonlyargs)
    call = ", ".join(repr(v) if i < positional else f"{n}={v!r}" for i, (n, v) in enumerate(arguments))
    module = relative.removesuffix(".py").replace("/", ".")
    if not all(part.isidentifier() for part in module.split(".")):
        return None
    return (f"from {module} import {function.name}\n\n\n"
            f"def test_{function.name.strip('_')}_does_not_fail_with_{re.sub(r'(?<!^)(?=[A-Z])', '_', event['error_type']).lower()}():\n"
            f"    # These arguments caused: {event['error_type']}: {event['error_message'].splitlines()[0][:100] if event['error_message'] else ''}\n"
            f"    # Add an assert for the result you expect.\n"
            f"    {function.name}({call})\n")


def explain(event: dict, read: Callable[[str], tuple[Path, str, str] | None], changes: list[dict] | None = None) -> dict:
    """`read` gives (path, text, relative path) for files of the project, and None for all others."""
    frames = event.get("frames") or []
    own = [f for f in frames if f.get("own")]
    frame = own[-1] if own else frames[-1] if frames else None
    source = relative = None
    if frame and own:
        opened = read(frame["filename"])
        if opened:
            source, relative = Source(opened[0], opened[1]), opened[2]
            # The file may have changed since the error: then line numbers are not to be trusted
            code = " ".join(str(frame.get("code", "")).split())
            line = frame["lineno"]
            actual = " ".join(source.lines[line - 1].split()) if 0 < line <= len(source.lines) else ""
            if code and "[REDACTED]" not in code and "(cut)" not in code and code != actual:
                source = None
    finding = None
    if frame:
        is_js = Path(frame["filename"]).suffix in JS or (event.get("tags") or {}).get("language") == "javascript"
        for rule in [_javascript] if is_js else [_python_none, _python_name, _python_other]:
            try:
                finding = rule(event, frame, source)
            except (ValueError, KeyError, IndexError, AttributeError, TypeError, UnicodeError, RecursionError):
                finding = None  # an odd report must not stop the analysis
            if finding:
                break
    place = f"{relative or Path(frame['filename']).name}:{frame['lineno']}" if frame else "an unknown place"
    if finding is None:
        finding = Finding(f"{event['error_type']} in {place}: {event['error_message']}" if event["error_message"] else f"{event['error_type']} in {place}.", "unknown",
                          "There is no rule for this error. Look at the recorded values and at what happened before, or ask an AI model for its opinion.")
    if frames and own and frames[-1] is not own[-1]:
        library = Path(frames[-1]["filename"]).name
        finding.steps.append({"text": f"The error came from {frames[-1]['function']}() in {library}, which your code called", "line": frame["lineno"], "code": frame.get("code", "")})

    facts = [f"{event['error_type']}: {event['error_message']}"]
    if event.get("request"):
        facts.append(f"It happened during {event['request'].get('method')} {event['request'].get('path')}")
    for cause in event.get("causes") or []:
        facts.append(f"{'Caused by' if cause.get('direct') else 'While handling'} {cause['error_type']}: {cause['error_message']}")
    if changes:
        facts.append(f"The failing line was last changed in {changes[0]['commit']} ({changes[0]['subject']}), {changes[0]['when']}")
    if frame and own and source is None:
        facts.append("The source file is not available, or it has changed since the error, so no patch was made")
    steps = []
    if event.get("request"):
        steps.append({"text": f"A client sent {event['request'].get('method')} {event['request'].get('path')}"})
    steps += [{"text": f"{f['function']}() ran", "line": f["lineno"], "file": Path(f["filename"]).name, "code": f.get("code", "")} for f in own[:-1][-4:]]
    steps += finding.steps or ([{"text": f"{frame['function']}() failed", "line": frame["lineno"], "code": frame.get("code", "")}] if frame else [])
    steps.append({"text": f"{event['error_type']} was raised"})
    return {
        "summary": finding.summary, "basis": finding.basis, "suggestion": finding.suggestion, "facts": facts, "steps": steps, "place": place,
        "patch": make_patch(source, finding.patch, relative) if source and relative else None, "patch_note": finding.patch_note,
        "test": make_test(event, frame, source, relative) if frame and source and relative and relative.endswith(".py") else None,
        "source": "rules",
    }
