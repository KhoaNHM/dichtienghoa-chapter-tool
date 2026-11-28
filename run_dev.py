"""Local dev server with reliable hot reload.

Run:  python run_dev.py
Edits under app/ and web/ restart the server automatically, so changes take
effect immediately — no manual restart.

Why not `uvicorn --reload`? On this Windows setup uvicorn's own reloader detects
changes but fails to actually swap the worker (it keeps serving stale code). So
we drive the restart with watchfiles.run_process, which terminates and respawns
the whole server process on every change — guaranteed fresh code.
"""
from __future__ import annotations

import os


def _serve() -> None:
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("NOVEL_HOST", "0.0.0.0"),
        port=int(os.environ.get("NOVEL_PORT", "8765")),
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    try:
        from watchfiles import run_process
    except ImportError:
        # watchfiles ships with uvicorn[standard]; if missing, run once without reload.
        _serve()
    else:
        print("[run_dev] hot reload on app/ and web/ — edit and save, the server restarts itself.")
        run_process("app", "web", target=_serve)
