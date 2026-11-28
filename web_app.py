"""Backward-compatible launcher for the FastAPI application."""

import os

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("NOVEL_HOST", "0.0.0.0"),
        port=int(os.environ.get("NOVEL_PORT", "8765")),
    )
