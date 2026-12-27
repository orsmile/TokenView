"""Unified CLI entrypoint for TokenView (TUI and Web Server)."""

import importlib.util
import sys


def _has_textual() -> bool:
    return importlib.util.find_spec("textual") is not None


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] in ("tui", "ui"):
        from .tui import main as tui_main

        return tui_main(args[1:])

    if args and args[0] in ("serve", "web", "server"):
        from .http_server import main as web_main

        return web_main(args[1:])

    # Keep full backward compatibility when HTTP-specific flags are passed.
    http_flags = {"--port", "--host"}
    if any(a in http_flags or a.startswith("--port=") or a.startswith("--host=") for a in args):
        from .http_server import main as web_main

        return web_main(args)

    # Default to TUI when Textual is installed so users don't need to start a web server.
    if _has_textual():
        from .tui import main as tui_main

        return tui_main(args)

    from .http_server import main as web_main

    return web_main(args)
