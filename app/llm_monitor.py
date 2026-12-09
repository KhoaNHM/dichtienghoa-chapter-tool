"""Số liệu llama-server (cổng 8090) + tiến độ bonsai_draft.py cho trang /admin#/llm. Chỉ đọc."""
from __future__ import annotations

import csv
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from fastapi import APIRouter

from .db import DATA

router = APIRouter()
LLM_URL = os.environ.get("LLAMA_SERVER_URL", "http://127.0.0.1:8090")
DRAFTS = Path(DATA) / "drafts"
RUN = re.compile(r"^(\S+ \S+) sys=\w+ (\S+?)\.txt: (\d+) chunk, CN (\d+) đoạn / VI (\d+) đoạn, "
                 r"chữ Hán sót (\d+), (\d+) tok, ([\d.]+) tok/s, tổng (\d+)s")
# "1.56.241.285 I slot print_timing: ... n_gen = 162, tg = 20.56 t/s, tg_3s = 20.52 t/s" (phút.giây.ms.us từ lúc bật)
SPEED = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.\d+ .*tg_3s =\s*([\d.]+)")

STAMP = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.\d+ ")
EVAL = re.compile(r"\| +(prompt eval|eval) time = +([\d.]+) ms / +(\d+) tokens")
SERVER_EXE = os.environ.get("BONSAI_SERVER", "C:/llamacpp/llama-server.exe")
COUNTERS = [r"\GPU Adapter Memory(*)\Dedicated Usage", r"\GPU Adapter Memory(*)\Shared Usage",
            r"\GPU Engine(*engtype_Compute*)\Utilization Percentage", r"\Process(llama-server)\Working Set",
            r"\PhysicalDisk(_Total)\Disk Read Bytes/sec", r"\Processor(_Total)\% Processor Time"]
_hw = {"at": 0.0, "data": None, "gpu": None}
_hw_lock = threading.Lock()


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=20,
                          stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


def _sample_hw():
    """typeperf mất ~2 giây nên chạy ở luồng riêng; trang chỉ đọc kết quả gần nhất."""
    try:
        if _hw["gpu"] is None:
            m = re.search(r"Vulkan0: (.+?) \((\d+) MiB", _run([SERVER_EXE, "--list-devices"]))
            _hw["gpu"] = {"name": m[1], "vram": int(m[2]) * 1048576} if m else {}
        rows = [r for r in csv.reader(_run(["typeperf", *COUNTERS, "-sc", "1"]).splitlines()) if len(r) > 2]
        got: dict[str, list[float]] = {}
        for name, val in zip(rows[0][1:], rows[1][1:]):
            try:
                got.setdefault(name.rsplit("\\", 1)[1].lower(), []).append(float(val))
            except ValueError:
                pass
        pick = lambda key, fn=max: fn(got[key]) if got.get(key) else None
        _hw["data"] = {"vram_used": pick("dedicated usage"), "vram_shared": pick("shared usage"),
                       "gpu_load": pick("utilization percentage"), "proc_ram": pick("working set"),
                       "disk_read": pick("disk read bytes/sec"), "cpu_load": pick("% processor time")}
    except Exception:
        _hw["data"] = None
    finally:
        _hw["at"] = time.time()
        _hw_lock.release()


def _hardware():
    if sys.platform == "win32" and time.time() - _hw["at"] > 4 and _hw_lock.acquire(blocking=False):
        threading.Thread(target=_sample_hw, daemon=True).start()
    fresh = time.time() - _hw["at"] < 30
    return {**(_hw["gpu"] or {}), **((_hw["data"] or {}) if fresh else {})}


def _get(path: str):
    with urllib.request.urlopen(LLM_URL + path, timeout=2) as r:
        return json.load(r)


def _tail(path: Path, size: int) -> list[str]:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - size)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
        return lines[1:] if start else lines
    except OSError:
        return []


def _ram():
    if sys.platform != "win32":
        return None

    class Mem(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "avail", "tp", "ap", "tv", "av", "ev")]
    m = Mem()
    m.length = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    return {"total": m.total, "free": m.avail}


@router.get("/api/llm")
def llm_status():
    slot, online, model, info = None, False, None, {}
    try:
        s = _get("/slots")[0]
        online = True
        nxt = s.get("next_token") or {}
        nxt = nxt[0] if isinstance(nxt, list) and nxt else nxt or {}
        # chỉ trả số liệu, không trả nội dung prompt (app nghe trên LAN)
        slot = {"busy": bool(s.get("is_processing")), "n_ctx": s.get("n_ctx"),
                "prompt": s.get("n_prompt_tokens_processed", 0), "cached": s.get("n_prompt_tokens_cache", 0),
                "used": s.get("n_prompt_tokens", 0), "decoded": nxt.get("n_decoded", 0),
                "limit": s.get("params", {}).get("n_predict"),
                "temperature": s.get("params", {}).get("temperature")}
        props = _get("/props")
        model = Path(str(props.get("model_path", "")).replace("\\", "/")).name or None
        meta = _get("/v1/models")["data"][0].get("meta") or {}
        info = {"quant": props.get("model_ftype"), "build": props.get("build_info"),
                "n_ctx_train": meta.get("n_ctx_train"), "n_params": meta.get("n_params"), "size": meta.get("size")}
    except Exception:
        pass

    speed = []
    session = {"uptime": 0, "requests": 0, "prompt_tok": 0, "gen_tok": 0, "prompt_tps": None}
    for line in _tail(DRAFTS / "server.log", 3_000_000):
        st = STAMP.match(line)
        if st:
            session["uptime"] = int(st[1]) * 60 + int(st[2])
        ev = EVAL.search(line)
        if ev and ev[1] == "prompt eval":
            session["prompt_tok"] += int(ev[3])
            session["prompt_tps"] = round(int(ev[3]) / max(float(ev[2]) / 1000, 1e-6), 1)
        elif ev:
            session["gen_tok"] += int(ev[3])
            session["requests"] += 1
        m = SPEED.match(line)
        if m:
            speed.append({"t": int(m[1]) * 60 + int(m[2]) + int(m[3]) / 1000, "v": float(m[4])})

    runs = []
    for line in _tail(DRAFTS / "bonsai_runs.log", 20_000):
        m = RUN.match(line)
        if m:
            runs.append({"at": m[1], "name": m[2], "cn": int(m[4]), "vi": int(m[5]), "han": int(m[6]),
                         "tok": int(m[7]), "tps": float(m[8]), "secs": int(m[9])})

    progress = None
    try:
        progress = json.loads((DRAFTS / "progress.json").read_text(encoding="utf-8"))
        progress["elapsed"] = round(time.time() - progress["started"])
        progress["active"] = online and not progress.get("done") and time.time() - progress["updated"] < 900
    except (OSError, ValueError, KeyError):
        pass
    return {"online": online, "model": model, "slot": slot, "speed": speed[-200:], "runs": runs[::-1][:30],
            "progress": progress, "ram": _ram(), "hw": _hardware(), "session": session, "info": info}
