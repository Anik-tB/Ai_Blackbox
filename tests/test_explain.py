import subprocess

import pytest

from aidbg.analyzer.explain import explain
from aidbg.analyzer.fingerprint import compute_fingerprint, severity

HEAD = "class Shop:\n    def __init__(self):\n        self.users = {'ann': None}\n\n"


def reader(root):
    def read(filename):
        from pathlib import Path
        p = Path(filename)
        return (p, p.read_text(), p.relative_to(root).as_posix()) if p.is_relative_to(root) and p.exists() else None
    return read


def check_patch(root, patch):
    """The patch has to fit, and the new file has to be valid Python."""
    done = subprocess.run(["git", "apply", "-"], cwd=root, input=patch, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr + patch


def test_none_is_followed_to_its_origin_and_patch_works(fail):
    event, root = fail("""
def find(name):
    return {"ann": 1}.get(name)

def main(name="bob"):
    user = find(name)
    label = "User"
    if user.age > 3:
        return label
""")
    e = explain(event, reader(root))
    assert e["basis"] == "confirmed" and "`user` was None because line 6" in e["summary"] and "read .age" in e["summary"]
    check_patch(root, e["patch"])
    new = (root / "shop.py").read_text()
    assert "    if user is None:\n        raise ValueError(\"user is missing\")\n    if user.age > 3:" in new
    event2, _ = fail(new)
    assert event2["error_message"] == "user is missing"


def test_patch_for_a_web_request_answers_404(fail):
    event, root = fail("from fastapi import HTTPException\n\ndef main():\n    order = None\n    return order.total\n")
    event["request"] = {"method": "GET", "path": "/orders/5"}
    e = explain(event, reader(root))
    assert "HTTPException(status_code=404, detail=\"Order not found\")" in e["patch"] and e["steps"][0]["text"] == "A client sent GET /orders/5"
    check_patch(root, e["patch"])


def test_the_right_one_of_several_values_is_named(fail):
    event, root = fail("class A:\n    name = 'x'\n\ndef main():\n    a, b = A(), None\n    return a.name + b.name\n")
    e = explain(event, reader(root))
    assert "`b` was None" in e["summary"] and e["basis"] == "confirmed"


def test_argument_none_is_blamed_on_the_caller_and_gives_a_test(fail):
    event, root = fail("def price(item, count):\n    return item['price'] * count\n", call="price(None, 2)")
    e = explain(event, reader(root))
    assert "the caller of price()" in e["summary"]
    assert "price(item=None, count=2)" in e["test"] and "from shop import price" in e["test"]
    (root / "test_it.py").write_text(e["test"])
    import sys
    assert subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_it.py"], cwd=root, capture_output=True).returncode == 1, "the test has to show the error"
    check_patch(root, e["patch"])


@pytest.mark.parametrize("code,summary,patch", [
    ("def main():\n    data = {'name': 1}\n    return data['nmae']\n", "looks like a typing mistake", "+    return data['name']"),
    ("def main():\n    data = {'a': 1}\n    return data['zzz']\n", "It had: a", "+    return data.get('zzz')"),
    ("def main():\n    totals = 5\n    return total\n", "does exist", "+    return totals"),
    ("class A:\n    def save(self): pass\n\ndef main():\n    ä = 'ü'; A().saev()\n", "'save' does exist", "A().save()"),
    ("def main():\n    values = []\n    return sum(values) / len(values)\n", "because the list was empty", None),
    ("def main():\n    values = [1, 2]\n    i = 2\n    return values[i]\n", "`values` had 2 elements", None),
    ("def main():\n    if 1 < 2:\n        raise RuntimeError('full')\n", "because `1 < 2` was true", None),
    ("def main():\n    import json\n    json.loads('')\n", "not valid JSON", None),
    ("def main(n=0):\n    return main(n + 1)\n", "kept calling itself", None),
    ("def main():\n    import no_such_thing\n", "could not find the package 'no_such_thing'", None),
    ("def main():\n    x = x + 1\n", "had no value yet", None),
])
def test_other_errors(fail, code, summary, patch):
    event, root = fail(code)
    e = explain(event, reader(root))
    assert summary in e["summary"], e["summary"]
    assert e["basis"] == "confirmed"
    if patch:
        assert patch in e["patch"]
        check_patch(root, e["patch"])
    else:
        assert e["patch"] is None


def test_nothing_is_invented_for_an_unknown_error(fail):
    event, root = fail("class PoolTimeout(Exception): pass\n\ndef use():\n    raise PoolTimeout('waited 5 s')\n\ndef main():\n    use()\n")
    e = explain(event, reader(root))
    text = str(e)
    assert "on purpose" in e["summary"] and "utilization" not in text and "500" not in text and e["patch"] is None
    event["frames"] = []
    assert explain(event, reader(root))["basis"] == "unknown"


def test_no_patch_when_the_file_changed(fail):
    event, root = fail("def main():\n    user = None\n    return user.name\n")
    (root / "shop.py").write_text("# new line\ndef main():\n    user = None\n    return user.name\n")
    e = explain(event, reader(root))
    assert e["patch"] is None and any("changed since" in f for f in e["facts"])


def test_no_patch_in_elif_or_one_line_code(fail):
    event, root = fail("def main():\n    u = None\n    if False:\n        pass\n    elif u.x:\n        pass\n")
    assert explain(event, reader(root))["patch"] is None
    event, root = fail("def main():\n    u = None; return u.x\n")
    assert explain(event, reader(root))["patch"] is None


def test_windows_line_ends_stay(fail, tmp_path):
    event, root = fail("def main():\n    u = None\n    return u.x\n")
    (root / "shop.py").write_bytes(b"def main():\r\n    u = None\r\n    return u.x\r\n")

    def read(filename):
        with open(filename, newline="") as f:
            from pathlib import Path
            return Path(filename), f.read(), "shop.py"
    e = explain(event, read)
    check_patch(root, e["patch"])
    assert (root / "shop.py").read_bytes().count(b"\r\n") == 5


def node_event(tmp_path, code):
    import json
    from conftest import ROOT
    path = tmp_path / "server.js"
    path.write_text(code)
    script = f"const a=require({json.dumps(str(ROOT / 'aidbg/agent/node_agent.cjs'))});try{{require({json.dumps(str(path))})}}catch(e){{console.log(JSON.stringify({{error_type:e.name,error_message:e.message,frames:a.parseStack(e.stack),tags:{{language:'javascript'}}}}))}}"
    return json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)


def test_javascript(tmp_path):
    event = node_event(tmp_path, "const order = { user: null }, other = { name: 1 };\nfunction label(o) {\n  return other.name + o.user.name;\n}\nlabel(order);\n")
    assert event["frames"][-1]["function"] == "label" and event["frames"][-1]["lineno"] == 3
    e = explain(event, reader(tmp_path))
    assert "`o.user` was null" in e["summary"] and "+  return other.name + o.user?.name;" in e["patch"]
    check_patch(tmp_path, e["patch"])
    event = node_event(tmp_path, "let u;\nu.name = 3;\n")
    e = explain(event, reader(tmp_path))
    assert "tried to set .name" in e["summary"] and e["patch"] is None


def test_fingerprint(fail):
    def make(value, service="a", line=0, code="x.y"):
        return {"error_type": "KeyError", "error_message": value, "tags": {"service": service}, "frames": [{"filename": "/x/app/a.py", "function": "f", "lineno": line, "own": True, "code": code}]}
    assert compute_fingerprint(make("a")) == compute_fingerprint(make("b", line=9))
    assert compute_fingerprint(make("a")) != compute_fingerprint(make("a", service="b"))
    assert compute_fingerprint(make("a")) != compute_fingerprint(make("a", code="z.y"))
    crash = {"error_type": "Crash", "error_message": "panic at 0x12 id 5", "frames": [], "tags": {}}
    assert compute_fingerprint(crash) == compute_fingerprint({**crash, "error_message": "panic at 0x99 id 7"}) != compute_fingerprint({**crash, "error_message": "other"})
    assert severity({"error_type": "X", "request": {}}, 1, 1) == "low" and severity({"error_type": "X", "request": {"path": "/"}}, 1, 1) == "high" and severity({"error_type": "X"}, 200, 150) == "critical"
