"""Python runs this file at the start of every program that `aidbg run` starts.

Only the agent is made available, not the other packages of aidbg, so that the
watched program keeps using its own versions.
"""

import os
import sys


def _continue_with_the_original():
    """The environment can have a sitecustomize of its own, which has to run too."""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in sys.path:
        if os.path.abspath(folder or ".") == here:
            continue
        path = os.path.join(folder, "sitecustomize.py")
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("sitecustomize", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules["sitecustomize"] = module
            spec.loader.exec_module(module)
            break


def _attach():
    import importlib.util
    folder = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if sys.version_info < (3, 10):
        return
    if "aidbg" not in sys.modules:
        spec = importlib.util.spec_from_file_location("aidbg", os.path.join(folder, "__init__.py"), submodule_search_locations=[folder])
        module = importlib.util.module_from_spec(spec)
        sys.modules["aidbg"] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop("aidbg", None)
            raise
    sys.modules["aidbg"].init()


if os.environ.get("AIDBG_ENDPOINT"):
    try:
        _attach()
    except Exception:
        pass
_continue_with_the_original()
