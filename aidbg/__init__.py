"""aidbg: records why a program failed.

This package and aidbg.agent only use the standard library, because they are
loaded into the program that is watched and must not disturb its packages.
"""

__version__ = "0.2.0"

from aidbg.agent.collector import AidbgMiddleware, add_breadcrumb, capture_exception, init, observe, set_tag

__all__ = ["AidbgMiddleware", "add_breadcrumb", "capture_exception", "init", "observe", "set_tag"]
