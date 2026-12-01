#!/usr/bin/env python3
"""Kilo MCP server exposing KDE desktop control tools.

Uses Sandbar-style desktop actions over a small HTTP control API in the
debian-kde container. If KDE_CONTROL_URL is set, it calls that API. Otherwise
it falls back to docker exec + xdotool/scrot against KDE_CONTAINER (default debian-kde).
"""
from __future__ import annotations

import base64, json, os, subprocess, time, urllib.request, math, random, threading, queue, atexit
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP, Image

CONTAINER = os.environ.get("KDE_CONTAINER", "debian-kde")
DISPLAY = os.environ.get("KDE_DISPLAY", ":1")
API_URL = os.environ.get("KDE_CONTROL_URL")
API_TOKEN = os.environ.get("KDE_CONTROL_TOKEN") or os.environ.get("SANDBAR_TOKEN")
CONTAINER_PYTHON = os.environ.get("KDE_CONTAINER_PYTHON")
CONTAINER_PYTHONPATH = os.environ.get("KDE_CONTAINER_PYTHONPATH", "")
WORKER_PATH = "/tmp/kde_vision_worker.py"
WORKER_LOCAL = os.path.join(os.path.dirname(__file__), "kde_vision_worker.py")

_CONTAINER_PYTHON_RESOLVED: str | None = None
_CONTAINER_PYTHON_LOCK = threading.Lock()


def _resolve_container_python() -> str:
    global _CONTAINER_PYTHON_RESOLVED
    with _CONTAINER_PYTHON_LOCK:
        if _CONTAINER_PYTHON_RESOLVED:
            return _CONTAINER_PYTHON_RESOLVED
        candidates = []
        if CONTAINER_PYTHON:
            candidates.append(CONTAINER_PYTHON)
        candidates.extend([
            "/opt/kde-venv/bin/python",
            "/opt/openadapt-venv/bin/python",
            "/lsiopy/bin/python3",
            "/usr/bin/python3",
            "python3",
        ])
        for cand in candidates:
            try:
                r = subprocess.run(
                    ["docker", "exec", CONTAINER, "bash", "-lc", f"test -x {json.dumps(cand)} || command -v {json.dumps(cand)} >/dev/null 2>&1"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0:
                    _CONTAINER_PYTHON_RESOLVED = cand
                    return cand
            except Exception:
                pass
        _CONTAINER_PYTHON_RESOLVED = "python3"
        return _CONTAINER_PYTHON_RESOLVED


def _container_python_env() -> list[str]:
    env_args = ["-e", f"DISPLAY={DISPLAY}", "-e", "XAUTHORITY=/config/.Xauthority",
                "-e", "HF_HOME=/config/.cache/huggingface", "-e", "XDG_CACHE_HOME=/config/.cache"]
    if CONTAINER_PYTHONPATH:
        env_args += ["-e", f"PYTHONPATH={CONTAINER_PYTHONPATH}"]
    return env_args

mcp = FastMCP("kde-desktop")

_VISION_WORKER: subprocess.Popen[str] | None = None
_VISION_LOCK = threading.RLock()



def _docker(cmd: list[str], capture: bool = True, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-e", f"DISPLAY={DISPLAY}", CONTAINER, *cmd],
        check=True, capture_output=capture, text=True, timeout=timeout,
    )


def _docker_sh(script: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-e", f"DISPLAY={DISPLAY}", CONTAINER, "bash", "-lc", script],
        capture_output=True, text=True, timeout=timeout,
    )


# --- Scoped file tools (container paths only) ---
_ALLOWED_ROOTS = ["/config", "/home/abc", "/tmp"]
_ALLOWED_ROOTS_REAL: list[str] | None = None


def _allowed_roots() -> list[str]:
    global _ALLOWED_ROOTS_REAL
    if _ALLOWED_ROOTS_REAL is not None:
        return _ALLOWED_ROOTS_REAL
    roots = []
    for r in _ALLOWED_ROOTS:
        try:
            out = _docker(["bash", "-lc", f"realpath -m {json.dumps(r)} 2>/dev/null || echo {json.dumps(r)}"], timeout=10).stdout.strip()
            roots.append(out.splitlines()[-1].strip() if out else r)
        except Exception:
            roots.append(r)
    _ALLOWED_ROOTS_REAL = roots
    return roots


def _resolve_allowed_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path required")
    if "\x00" in path:
        raise ValueError("invalid path")
    out = _docker(["bash", "-lc", f"realpath -m {json.dumps(path)}"], timeout=10).stdout.strip()
    rp = out.splitlines()[-1].strip() if out else ""
    if not rp:
        raise ValueError("could not resolve path")
    roots = _allowed_roots()
    if not any(rp == root or rp.startswith(root.rstrip("/") + "/") for root in roots):
        raise ValueError(f"path not allowed (must be under {roots})")
    return rp

_ALLOWED_BUTTONS = {"left": "1", "middle": "2", "right": "3", "double": "1"}
_ALLOWED_SCROLL = {"up": "4", "down": "5", "left": "6", "right": "7"}
_ALLOWED_STRATEGIES = {"auto", "text", "color", "template", "object", "mirage"}
_ALLOWED_FAST_ACTIONS = {"click", "move", "double", "right"}
_RUNS_DIR = Path(__file__).resolve().parent / ".kilo" / "runs"
_RUNS_DIR.mkdir(parents=True, exist_ok=True)
_RUN_LOG = _RUNS_DIR / f"actions-{time.strftime('%Y%m%d')}.jsonl"


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "status": "error", "error_code": code, "error": message, **extra}


def _clamp_int(name: str, v: Any, lo: int, hi: int) -> int:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise ValueError(f"{name} must be number")
    i = int(v)
    if i < lo or i > hi:
        raise ValueError(f"{name} out of range {lo}..{hi}")
    return i


def _validate_xy(x: Any, y: Any) -> tuple[int, int]:
    return _clamp_int("x", x, -10000, 20000), _clamp_int("y", y, -10000, 20000)


def _validate_region(region: Any) -> list[int] | None:
    if region is None:
        return None
    if not isinstance(region, list) or len(region) != 4 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in region):
        raise ValueError("region must be [x1,y1,x2,y2]")
    x1, y1, x2, y2 = [int(v) for v in region]
    if x2 <= x1 or y2 <= y1:
        raise ValueError("region must have x2>x1 and y2>y1")
    if min(x1, y1) < -10000 or max(x2, y2) > 20000:
        raise ValueError("region out of range")
    return [x1, y1, x2, y2]


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = k.lower()
            if any(s in lk for s in ("password", "token", "secret", "key")) and isinstance(v, str):
                out[k] = "<redacted>"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj[:50]]
    if isinstance(obj, str) and len(obj) > 500:
        return obj[:500] + "...<truncated>"
    return obj


def _audit(tool: str, args: dict[str, Any], result: Any, t0: float) -> None:
    try:
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tool": tool,
            "args": _redact(args),
            "duration_ms": int((time.time() - t0) * 1000),
            "ok": bool(result.get("ok", result.get("status") not in ("error", "needs_human"))) if isinstance(result, dict) else True,
            "status": result.get("status") if isinstance(result, dict) else "ok",
        }
        if isinstance(result, dict):
            for k in ("error", "error_code", "target", "confidence", "verified", "method", "reason"):
                if k in result:
                    rec[k] = _redact(result[k])
        with _RUN_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _tool(name: str, args: dict[str, Any], fn):
    t0 = time.time()
    try:
        r = fn()
    except subprocess.TimeoutExpired as e:
        r = _err("timeout", f"{name} timed out", timeout=getattr(e, "timeout", None))
    except ValueError as e:
        r = _err("invalid_input", str(e))
    except Exception as e:
        r = _err("internal_error", str(e)[:500])
    _audit(name, args, r, t0)
    if isinstance(r, dict):
        r.setdefault("tool", name)
        r.setdefault("duration_ms", int((time.time() - t0) * 1000))
    return r


def _xinput(*args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    # Deterministic fixed-argv input helper inside container (libxdo+XTEST, same DISPLAY, XSync).
    return _docker(["/usr/local/bin/kde_xinput", *args], capture_output=True, timeout=timeout)


def _ensure_vision_worker() -> subprocess.Popen[str]:
    global _VISION_WORKER
    with _VISION_LOCK:
        if _VISION_WORKER and _VISION_WORKER.poll() is None:
            return _VISION_WORKER
        # copy worker script into container
        subprocess.run(["docker", "cp", WORKER_LOCAL, f"{CONTAINER}:{WORKER_PATH}"], check=True, capture_output=True, text=True)
        cmd = ["docker", "exec", "-i", *_container_python_env(),
               CONTAINER, _resolve_container_python(), "-u", WORKER_PATH]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        # wait for ready line
        try:
            assert proc.stdout
            ready = proc.stdout.readline()
            obj = json.loads(ready) if ready else {}
            if not obj.get("ready"):
                err = ""
                try:
                    if proc.stderr:
                        err = proc.stderr.read()[-500:]
                except Exception:
                    pass
                raise RuntimeError(f"vision worker not ready: {ready[:200]} {err[:300]}")
        except Exception as e:
            try:
                proc.kill()
                proc.communicate(timeout=2)
            except Exception:
                pass
            raise RuntimeError(f"vision worker failed to start: {e}")
        _VISION_WORKER = proc
        return _VISION_WORKER


def _vision_worker_call(req: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    global _VISION_WORKER
    with _VISION_LOCK:
        proc = _ensure_vision_worker()
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line: queue.Queue[Any] = queue.Queue()

            def read_line() -> None:
                try:
                    line.put(proc.stdout.readline())
                except Exception as e:
                    line.put(e)

            t = threading.Thread(target=read_line, daemon=True)
            t.start()
            t.join(timeout)
            if t.is_alive():
                err = ""
                try:
                    proc.kill()
                    _, stderr = proc.communicate(timeout=3)
                    err = (stderr or "")[-1000:]
                except Exception as e:
                    err = f"{err}\n{e}"[-1000:]
                _VISION_WORKER = None
                return {"ok": False, "error": f"vision worker timeout after {timeout}s", "stderr": err[-1000:]}
            item = line.get()
            if isinstance(item, Exception):
                raise item
            if not item:
                err = ""
                try:
                    if proc.poll() is not None:
                        _, stderr = proc.communicate(timeout=2)
                        err = (stderr or "")[-1000:]
                except Exception:
                    pass
                _VISION_WORKER = None
                return {"ok": False, "error": f"vision worker closed stdout: {err[-300:]}"}
            return json.loads(item)
        except Exception as e:
            err = ""
            try:
                proc.kill()
                _, stderr = proc.communicate(timeout=2)
                err = (stderr or "")[-1000:]
            except Exception:
                pass
            _VISION_WORKER = None
            return {"ok": False, "error": str(e), "stderr": err[-1000:]}


def _stop_vision_worker():
    global _VISION_WORKER
    with _VISION_LOCK:
        proc = _VISION_WORKER
        _VISION_WORKER = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


atexit.register(_stop_vision_worker)


def _api(method: str, path: str, body: dict | None = None, timeout: int = 130) -> dict:
    if not API_URL:
        raise RuntimeError("no api")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_URL.rstrip("/") + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if API_TOKEN:
        req.add_header("Authorization", f"Bearer {API_TOKEN}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _try_api(method: str, path: str, body: dict | None = None):
    if not API_URL:
        return None
    try:
        return _api(method, path, body)
    except Exception:
        return None


def _human_move(x: int, y: int, duration: float = 0.45, steps: int = 0) -> None:
    """Fast visible move: single xdotool motion. Kept for API compatibility."""
    _docker(["xdotool", "mousemove", str(int(x)), str(int(y))])


def _screenshot_png() -> bytes:
    res = _try_api("GET", "/screenshot")
    if res and "image" in res:
        return base64.b64decode(res["image"])
    remote = "/tmp/kde_mcp_shot.png"
    _docker(["scrot", "-p", "-o", remote])
    p = subprocess.run(["docker", "exec", CONTAINER, "base64", "-w0", remote], check=True, capture_output=True, text=True)
    return base64.b64decode(p.stdout)



def _detect_text_boxes(png: bytes, query: str | None = None, max_items: int = 40) -> list[dict[str, Any]]:
    import cv2, numpy as np
    from rapidocr_onnxruntime import RapidOCR
    img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return []
    ocr = _detect_text_boxes._ocr if hasattr(_detect_text_boxes, "_ocr") else None
    if ocr is None:
        ocr = RapidOCR()
        _detect_text_boxes._ocr = ocr
    result, _ = ocr(img)
    items = []
    q = (query or "").lower().strip()
    for line in result or []:
        box, text, score = line[0], str(line[1]), float(line[2])
        if q and q not in text.lower():
            continue
        xs = [int(p[0]) for p in box]
        ys = [int(p[1]) for p in box]
        x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
        items.append({"text": text, "score": score, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "cx": (x1+x2)//2, "cy": (y1+y2)//2})
        if len(items) >= max_items:
            break
    return items


@mcp.tool(description="Get desktop info: display, resolution, capabilities.")
def desktop_info() -> Any:
    args = {}
    def run():
        res = _try_api("GET", "/info")
        if res:
            return {"ok": True, "status": "ok", **res}
        geo = _docker(["xdotool", "getdisplaygeometry"], timeout=10).stdout.strip().split()
        return {"ok": True, "status": "ok", "display": DISPLAY, "resolution": {"width": int(geo[0]), "height": int(geo[1])}, "mode": "docker-exec"}
    return _tool("desktop_info", args, run)


@mcp.tool(description="Capture the KDE desktop screenshot as PNG.")
def desktop_screenshot() -> Image:
    res = _try_api("GET", "/screenshot")
    if res and "image" in res:
        return Image(data=base64.b64decode(res["image"]), format="png")
    remote = "/tmp/kde_mcp_shot.png"
    _docker(["scrot", "-p", "-o", remote], timeout=15)
    p = subprocess.run(["docker", "exec", CONTAINER, "base64", "-w0", remote], check=True, capture_output=True, text=True, timeout=15)
    return Image(data=base64.b64decode(p.stdout), format="png")


@mcp.tool(description="Observe desktop state for agent loop: resolution, mouse, active window. Use with desktop_screenshot for visual state.")
def desktop_observe() -> Any:
    args = {}
    def run():
        res = _try_api("GET", "/observe")
        if res:
            return {"ok": True, "status": "ok", **res}
        info = desktop_info()
        mouse = desktop_mouse_position()
        try:
            active = desktop_active_window()
        except Exception as e:
            active = {"error": str(e)}
        return {"ok": True, "status": "ok", "display": info.get("display", DISPLAY) if isinstance(info, dict) else DISPLAY, "resolution": info.get("resolution") if isinstance(info, dict) else None, "mouse": mouse, "active_window": active}
    return _tool("desktop_observe", args, run)


@mcp.tool(description="Get current mouse pointer position.")
def desktop_mouse_position() -> Any:
    args = {}
    def run():
        res = _try_api("GET", "/mouse")
        if res:
            return {"ok": True, "status": "ok", **res}
        out = _docker(["xdotool", "getmouselocation", "--shell"], timeout=10).stdout
        vals = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if k in ("X", "Y") and v.lstrip("-").isdigit():
                    vals[k.lower()] = int(v)
        return {"ok": True, "status": "ok", "x": vals.get("x", 0), "y": vals.get("y", 0)}
    return _tool("desktop_mouse_position", args, run)



@mcp.tool(description="Click desktop at x,y. button: left|right|middle|double. human=true moves pointer before click.")
def desktop_click(x: int, y: int, button: str = "left", human: bool = False, duration: float = 0.45) -> Any:
    args = {"x": x, "y": y, "button": button, "human": human, "duration": duration}
    def run():
        xi, yi = _validate_xy(x, y)
        if button not in _ALLOWED_BUTTONS:
            raise ValueError(f"button must be one of {sorted(_ALLOWED_BUTTONS)}")
        dur = float(duration)
        if dur < 0 or dur > 10:
            raise ValueError("duration out of range 0..10")
        if not human and _try_api("POST", "/click", {"x": xi, "y": yi, "button": button}) is not None:
            return {"ok": True, "status": "ok", "action": "click", "x": xi, "y": yi, "button": button}
        if human:
            _human_move(xi, yi, duration=dur)
        b = _ALLOWED_BUTTONS[button]
        rep = "2" if button == "double" else "1"
        try:
            _xinput("click", str(xi), str(yi), b if rep == "1" else "1")
            if rep == "2":
                _xinput("click", str(xi), str(yi), "1")
        except Exception:
            _docker(["xdotool", "mousemove", str(xi), str(yi), "click", "--repeat", rep, b], timeout=15)
        return {"ok": True, "status": "ok", "action": "click", "x": xi, "y": yi, "button": button, "human": bool(human)}
    return _tool("desktop_click", args, run)


@mcp.tool(description="Move mouse pointer to x,y. human=true uses visible human-like motion.")
def desktop_move(x: int, y: int, human: bool = False, duration: float = 0.45) -> Any:
    args = {"x": x, "y": y, "human": human, "duration": duration}
    def run():
        xi, yi = _validate_xy(x, y)
        dur = float(duration)
        if dur < 0 or dur > 10:
            raise ValueError("duration out of range 0..10")
        if not human and _try_api("POST", "/move", {"x": xi, "y": yi}) is not None:
            return {"ok": True, "status": "ok", "action": "move", "x": xi, "y": yi}
        if human:
            _human_move(xi, yi, duration=dur)
        else:
            try:
                _xinput("move", str(xi), str(yi))
            except Exception:
                _docker(["xdotool", "mousemove", str(xi), str(yi)], timeout=15)
        return {"ok": True, "status": "ok", "action": "move", "x": xi, "y": yi, "human": bool(human)}
    return _tool("desktop_move", args, run)


@mcp.tool(description="Drag mouse from from_x,from_y to to_x,to_y. human=true moves with visible human-like motion.")
def desktop_drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left", human: bool = False, duration: float = 0.45) -> Any:
    args = {"from_x": from_x, "from_y": from_y, "to_x": to_x, "to_y": to_y, "button": button, "human": human, "duration": duration}
    def run():
        fx, fy = _validate_xy(from_x, from_y)
        tx, ty = _validate_xy(to_x, to_y)
        if button not in ("left", "middle", "right"):
            raise ValueError("button must be left|middle|right")
        dur = float(duration)
        if dur < 0 or dur > 10:
            raise ValueError("duration out of range 0..10")
        body = {"from_x": fx, "from_y": fy, "to_x": tx, "to_y": ty, "button": button}
        if not human and _try_api("POST", "/drag", body) is not None:
            return {"ok": True, "status": "ok", "action": "drag", **body}
        b = {"left": "1", "middle": "2", "right": "3"}[button]
        if human:
            _human_move(fx, fy, duration=max(0.1, dur * 0.4))
            _docker(["xdotool", "mousedown", b], timeout=15)
            _human_move(tx, ty, duration=dur)
            _docker(["xdotool", "mouseup", b], timeout=15)
        else:
            try:
                _xinput("move", str(fx), str(fy))
                _xinput("mousedown", b)
                _xinput("move", str(tx), str(ty))
                _xinput("mouseup", b)
            except Exception:
                _docker(["xdotool", "mousemove", str(fx), str(fy), "mousedown", b, "mousemove", str(tx), str(ty), "mouseup", b], timeout=20)
        return {"ok": True, "status": "ok", "action": "drag", **body, "human": bool(human)}
    return _tool("desktop_drag", args, run)


@mcp.tool(description="Scroll at desktop coordinates. direction: up|down|left|right, amount: 1-20.")
def desktop_scroll(x: int, y: int, amount: int = 3, direction: str = "down") -> Any:
    args = {"x": x, "y": y, "amount": amount, "direction": direction}
    def run():
        xi, yi = _validate_xy(x, y)
        if direction not in _ALLOWED_SCROLL:
            raise ValueError("direction must be up|down|left|right")
        amt = _clamp_int("amount", amount, 1, 20)
        if _try_api("POST", "/scroll", {"x": xi, "y": yi, "amount": amt, "direction": direction}) is not None:
            return {"ok": True, "status": "ok", "action": "scroll", "x": xi, "y": yi, "amount": amt, "direction": direction}
        btn = _ALLOWED_SCROLL[direction]
        try:
            _xinput("move", str(xi), str(yi))
            for _ in range(amt):
                _xinput("click", str(xi), str(yi), btn)
        except Exception:
            _docker(["xdotool", "mousemove", str(xi), str(yi), "click", "--repeat", str(amt), btn], timeout=20)
        return {"ok": True, "status": "ok", "action": "scroll", "x": xi, "y": yi, "amount": amt, "direction": direction}
    return _tool("desktop_scroll", args, run)


@mcp.tool(description="Type text into the focused desktop application.")
def desktop_type(text: str) -> Any:
    args = {"text": text}
    def run():
        if not isinstance(text, str):
            raise ValueError("text must be string")
        if len(text) > 20000:
            raise ValueError("text too long")
        if _try_api("POST", "/type", {"text": text}) is not None:
            return {"ok": True, "status": "ok", "action": "type", "chars": len(text)}
        try:
            _xinput("type", text, timeout=30)
        except Exception:
            _docker(["xdotool", "type", "--clearmodifiers", "--delay", "30", "--", text], timeout=30)
        return {"ok": True, "status": "ok", "action": "type", "chars": len(text)}
    return _tool("desktop_type", args, run)


@mcp.tool(description="Press an X11 key/chord, e.g. Return, ctrl+l, alt+F4.")
def desktop_key(key: str) -> Any:
    args = {"key": key}
    def run():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_+\-]+", key):
            raise ValueError("key must match [A-Za-z0-9_+-]+")
        if _try_api("POST", "/key", {"key": key}) is not None:
            return {"ok": True, "status": "ok", "action": "key", "key": key}
        try:
            _xinput("key", key, timeout=15)
        except Exception:
            _docker(["xdotool", "key", "--clearmodifiers", "--", key], timeout=15)
        return {"ok": True, "status": "ok", "action": "key", "key": key}
    return _tool("desktop_key", args, run)


@mcp.tool(description="Get active window id, name, pid, and geometry.")
def desktop_active_window() -> dict[str, Any]:
    args = {}
    def run():
        res = _try_api("GET", "/window/active")
        if res:
            return res
        wid = _docker(["xdotool", "getactivewindow"], timeout=10).stdout.strip()
        name = _docker(["xdotool", "getwindowname", wid], timeout=10).stdout.rstrip("\n")
        pid = _docker(["xdotool", "getwindowpid", wid], timeout=10).stdout.strip()
        geo = _docker(["xdotool", "getwindowgeometry", "--shell", wid], timeout=10).stdout
        g = {}
        for line in geo.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                g[k] = int(v) if v.lstrip("-").isdigit() else v
        return {"ok": True, "status": "ok", "id": wid, "name": name, "pid": int(pid), "geometry": g}
    return _tool("desktop_active_window", args, run)


@mcp.tool(description="List visible desktop windows.")
def desktop_windows() -> Any:
    args = {}
    def run():
        res = _try_api("GET", "/windows")
        if res and "windows" in res:
            return {"ok": True, "status": "ok", "windows": res["windows"]}
        p = _docker_sh("xdotool search --onlyvisible --name '' 2>/dev/null | head -50", timeout=15)
        wins = []
        for wid in p.stdout.splitlines():
            wid = wid.strip()
            if not wid.isdigit():
                continue
            try:
                name = _docker(["xdotool", "getwindowname", wid], timeout=5).stdout.rstrip("\n")
                pid = _docker(["xdotool", "getwindowpid", wid], timeout=5).stdout.strip()
                wins.append({"id": wid, "name": name, "pid": int(pid)})
            except Exception:
                pass
        return {"ok": True, "status": "ok", "windows": wins}
    return _tool("desktop_windows", args, run)


@mcp.tool(description="Focus window by id or by name substring")
def desktop_focus_window(window_id: str | None = None, name: str | None = None) -> Any:
    args = {"window_id": window_id, "name": name}
    def run():
        body: dict[str, Any] = {}
        if window_id: body["id"] = window_id
        if name: body["name"] = name
        if _try_api("POST", "/window/focus", body) is not None:
            return {"ok": True, "status": "ok", **body}
        if window_id:
            wid = str(window_id).strip()
            if not wid.isdigit():
                raise ValueError("window_id must be numeric")
            try:
                _xinput("focus", wid, timeout=10)
            except Exception:
                _docker(["xdotool", "windowactivate", "--sync", wid], timeout=10)
            return {"ok": True, "status": "ok", "id": wid}
        if name:
            needle = str(name).strip()
            if not needle:
                raise ValueError("name required")
            wid = None
            for cmd in (["xdotool", "search", "--name", "--onlyvisible", needle], ["xdotool", "search", "--name", needle]):
                r = subprocess.run(["docker", "exec", "-e", f"DISPLAY={DISPLAY}", CONTAINER, *cmd], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
                found = [ln.strip() for ln in r.stdout.splitlines() if ln.strip().isdigit()]
                if r.returncode == 0 and found:
                    wid = found[-1]
                    break
            if not wid:
                wr = desktop_windows()
                for w in (wr.get("windows") or []):
                    if needle.lower() in str(w.get("name", "")).lower():
                        wid = str(w.get("id"))
                        break
            if not wid:
                return {"ok": False, "status": "error", "error_code": "not_found", "error": f"window not found: {needle}"}
            try:
                _xinput("focus", wid, timeout=10)
            except Exception:
                _docker(["xdotool", "windowactivate", "--sync", wid], timeout=10)
            return {"ok": True, "status": "ok", "id": wid, "name": needle}
        raise ValueError("window_id or name required")
    return _tool("desktop_focus_window", args, run)


@mcp.tool(description="Launch a command/app in the desktop session (non-blocking). Idempotent for known desktop apps by window name.")
def desktop_launch(command: str, window_name: str | None = None) -> Any:
    args = {"command": command, "window_name": window_name}
    def run():
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command required")
        if len(command) > 4000:
            raise ValueError("command too long")
        needle = (window_name or "").strip().lower()
        if needle:
            wr = desktop_windows()
            wins = wr.get("windows", []) if isinstance(wr, dict) else wr
            for w in wins:
                if isinstance(w, dict) and needle in str(w.get("name", "")).lower():
                    try:
                        desktop_focus_window(window_id=str(w.get("id")))
                    except Exception:
                        pass
                    return {"ok": True, "status": "already_running", "command": command, "window": w, "verified": True}
        if _try_api("POST", "/launch", {"command": command}) is not None:
            return {"ok": True, "status": "launched", "command": command}
        script = f"nohup bash -lc {json.dumps(command)} >/tmp/kde-launch.log 2>&1 & echo $!"
        p = _docker_sh(script, timeout=15)
        return {"ok": True, "status": "launched", "command": command, "pid": p.stdout.strip()}
    return _tool("desktop_launch", args, run)


@mcp.tool(description="Wait for N seconds (max 30). Useful between UI actions.")
def desktop_wait(seconds: float = 1.0) -> Any:
    args = {"seconds": seconds}
    def run():
        s = float(seconds)
        if s < 0 or s > 30:
            raise ValueError("seconds out of range 0..30")
        time.sleep(s)
        return {"ok": True, "status": "ok", "waited": s}
    return _tool("desktop_wait", args, run)


@mcp.tool(description="Get clipboard text content.")
def desktop_clipboard_get() -> Any:
    args = {}
    def run():
        res = _try_api("GET", "/clipboard")
        if res:
            return {"ok": True, "status": "ok", **res}
        p = _docker_sh("xclip -selection clipboard -o 2>/dev/null || xsel --clipboard --output 2>/dev/null || true", timeout=10)
        return {"ok": True, "status": "ok", "text": p.stdout[-100000:]}
    return _tool("desktop_clipboard_get", args, run)


@mcp.tool(description="Set clipboard text content.")
def desktop_clipboard_set(text: str) -> Any:
    args = {"text_len": len(text) if isinstance(text, str) else None}
    def run():
        if not isinstance(text, str) or len(text) > 200000:
            raise ValueError("text must be string <=200000 chars")
        if _try_api("POST", "/clipboard", {"text": text}) is not None:
            return {"ok": True, "status": "ok"}
        proc = subprocess.run(
            ["docker", "exec", "-i", "-e", f"DISPLAY={DISPLAY}", CONTAINER, "bash", "-lc", "xclip -selection clipboard"],
            input=text, text=True, capture_output=True, timeout=15,
        )
        if proc.returncode != 0:
            subprocess.run(
                ["docker", "exec", "-i", "-e", f"DISPLAY={DISPLAY}", CONTAINER, "bash", "-lc", "xsel --clipboard --input"],
                input=text, text=True, capture_output=True, check=True, timeout=15,
            )
        return {"ok": True, "status": "ok"}
    return _tool("desktop_clipboard_set", args, run)



@mcp.tool(description="Check persistent vision worker health (ping, python, worker pid/state). Fast, no model inference.")
def desktop_vision_health() -> Any:
    args = {}
    def run():
        t0 = time.time()
        r = _vision_worker_call({"cmd": "ping"}, timeout=30)
        r["wall_ms"] = int((time.time() - t0) * 1000)
        r["container_python"] = _CONTAINER_PYTHON_RESOLVED or _resolve_container_python()
        r["worker_path"] = WORKER_PATH
        return r
    return _tool("desktop_vision_health", args, run)


@mcp.tool(description="Fast OCR text detection from screenshot using RapidOCR. Optionally filter by query substring. Uses persistent in-container worker for speed.")
def desktop_detect_text(query: str | None = None, max_items: int = 40, region: list[int] | None = None) -> Any:
    args = {"query": query, "max_items": max_items, "region": region}
    def run():
        reg = _validate_region(region)
        lim = _clamp_int("max_items", max_items, 1, 100)
        res = _vision_worker_call({"cmd": "detect_text", "query": query, "max_items": lim, "region": reg}, timeout=60)
        if res.get("ok"):
            return res
        png = _screenshot_png()
        try:
            items = _detect_text_boxes(png, query=query, max_items=lim)
            return {"ok": True, "count": len(items), "query": query, "items": items, "fallback": "host"}
        except Exception:
            return {"ok": False, "status": "error", "error_code": "ocr_failed", "error": str(res.get("error", "detect_text failed"))[:300], **res}
    return _tool("desktop_detect_text", args, run)



_LAYA_AGENT = None

def _get_laya():
    global _LAYA_AGENT
    if _LAYA_AGENT is None:
        import laya
        _LAYA_AGENT = laya.load("convaiinnovations/laya")
    return _LAYA_AGENT


@mcp.tool(description="Detect objects with Mirage (persistent worker). Returns objects with score >= min_score. Use for semantic visual targets like dog/car.")
def desktop_detect_objects(query: str | None = None, min_score: float = 0.5, max_objects: int = 20, region: list[int] | None = None) -> Any:
    args = {"query": query, "min_score": min_score, "max_objects": max_objects, "region": region}
    def run():
        reg = _validate_region(region)
        ms = float(min_score)
        if not (0.0 <= ms <= 1.0):
            raise ValueError("min_score out of range 0..1")
        lim = _clamp_int("max_objects", max_objects, 1, 50)
        r = _vision_worker_call({"cmd": "detect_objects", "query": query, "min_score": ms, "max_objects": lim, "region": reg}, timeout=180)
        return r
    return _tool("desktop_detect_objects", args, run)


@mcp.tool(description="Decide which observed candidate matches a goal using Laya (typed choice). Candidates: list of {id,label,cx,cy,...}. Returns selected candidate + confidence. Lazy-loads model.")
def desktop_decide(goal: str, candidates: list[dict[str, Any]], threshold: float = 0.7) -> dict[str, Any]:
    if not candidates:
        return {"status": "needs_fallback", "reason": "no candidates"}
    # Deterministic fast path: exact/substring label match against goal tokens.
    goal_l = (goal or "").lower()
    scored = []
    for i, c in enumerate(candidates):
        label = str(c.get("label") or c.get("text") or c.get("name") or c.get("id") or i).lower()
        score = 0.0
        if label and label in goal_l:
            score = 0.95
        else:
            toks = [t for t in re.findall(r"[a-z0-9]+", label) if len(t) > 2]
            if toks:
                score = sum(1 for t in toks if t in goal_l) / len(toks)
        scored.append((score, i, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_i, best_c = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= 0.8 and (best_score - second) >= 0.2:
        return {"status": "selected", "goal": goal, "selected": best_c, "choice": str(best_c.get("id", best_i)), "confidence": float(best_score), "latency_ms": 0, "method": "deterministic"}
    # Optional Laya fallback (lazy, bounded). Disabled by default because predict can be slow/hang on some hosts.
    if os.environ.get("KDE_ENABLE_LAYA_DECIDE") != "1":
        return {"status": "needs_fallback", "reason": "ambiguous candidates; deterministic match below threshold", "goal": goal, "confidence": float(best_score), "method": "deterministic"}
    options = []
    for i, c in enumerate(candidates):
        cid = str(c.get("id", i))
        label = str(c.get("label") or c.get("text") or c.get("name") or cid)
        options.append(f"{cid}: {label}")
    options.append("none: none of the candidates match")
    try:
        agent = _get_laya()
    except Exception as e:
        return {"status": "needs_fallback", "reason": f"laya unavailable: {e}", "goal": goal, "confidence": float(best_score)}
    state = {"goal": goal, "candidates": candidates}
    criteria = {opt: opt for opt in options}
    questions = {"pick": {"type": "choice", "instructions": f"Select the candidate that best matches the goal: {goal}. Return none if no candidate matches.", "question": f"Which candidate best matches the goal: {goal}?", "criteria": criteria}}
    t0 = time.time()
    try:
        out = agent.predict(state, questions)
    except Exception as e:
        return {"status": "needs_fallback", "reason": f"laya predict failed: {e}", "goal": goal, "latency_ms": int((time.time()-t0)*1000), "confidence": float(best_score)}
    ms = int((time.time() - t0) * 1000)
    pick = out.get("pick", out) if isinstance(out, dict) else {}
    probs = pick.get("probabilities") or pick.get("scores") or {}
    choice = pick.get("choice") or pick.get("answer") or pick.get("selected")
    if isinstance(choice, int) and 0 <= choice < len(options):
        choice = options[choice]
    if not choice and isinstance(probs, dict) and probs:
        choice = max(probs, key=probs.get)
    conf = float(probs.get(choice, 0.0)) if isinstance(probs, dict) else 0.0
    selected = None
    for i, opt in enumerate(options[:-1]):
        if choice == opt or (isinstance(choice, str) and choice.startswith(str(candidates[i].get("id", i)) + ":")):
            selected = candidates[i]
            break
    status = "selected" if selected and conf >= threshold and not str(choice).startswith("none:") else "needs_fallback"
    return {"status": status, "goal": goal, "selected": selected, "choice": choice, "confidence": conf, "latency_ms": ms, "method": "laya"}



@mcp.tool(description="Fast deterministic screen action: capture with OpenCV, find target by text/color/template, click immediately. Uses persistent worker. No deep checks. strategy: auto|text|color|template|object")
def desktop_fast_action(
    action: str = "click",
    text: str | None = None,
    template_path: str | None = None,
    color: str | None = None,  # hex like #1a73e8 or name blue/red/green
    region: list[int] | None = None,  # [x1,y1,x2,y2]
    strategy: str = "auto",
    threshold: float = 0.8,
    button: str = "left",
    human: bool = False,
    duration: float = 0.45,
    min_score: float = 0.5,
) -> Any:
    """Run in-container persistent vision worker for fast deterministic targeting, then act via xdotool."""
    args = {"action": action, "text": text, "template_path": template_path, "color": color, "region": region, "strategy": strategy, "threshold": threshold, "button": button, "human": human, "duration": duration, "min_score": min_score}
    def run():
        act = action if action in _ALLOWED_FAST_ACTIONS else None
        if act is None:
            raise ValueError(f"action must be one of {sorted(_ALLOWED_FAST_ACTIONS)}")
        if strategy not in _ALLOWED_STRATEGIES:
            raise ValueError(f"strategy must be one of {sorted(_ALLOWED_STRATEGIES)}")
        if button not in ("left", "right", "middle"):
            raise ValueError("button must be left|right|middle")
        if not (0.0 <= float(threshold) <= 1.0):
            raise ValueError("threshold out of range 0..1")
        if not (0.0 <= float(min_score) <= 1.0):
            raise ValueError("min_score out of range 0..1")
        reg = _validate_region(region)
        # object/mirage strategy: semantic visual target
        if strategy in ("object", "mirage"):
            det = _vision_worker_call({"cmd": "detect_objects", "query": text, "min_score": float(min_score), "max_objects": 20, "region": reg}, timeout=180)
            candidates = det.get("items") or []
            if not candidates:
                return {"ok": False, "status": "no_target", "reason": "no target", **det}
            res = {"ok": True, "method": "mirage", "candidates": candidates, "ms": det.get("ms"), "resolution": det.get("resolution")}
        else:
            req = {
                "cmd": "fast_action", "text": text, "template_path": template_path, "color": color,
                "region": reg, "strategy": strategy, "threshold": float(threshold),
            }
            res = _vision_worker_call(req, timeout=max(15, 60))
            if (not res.get("ok") or not (res.get("candidates") or [])) and strategy == "auto" and text:
                det = _vision_worker_call({"cmd": "detect_objects", "query": text, "min_score": float(min_score), "max_objects": 20, "region": reg}, timeout=180)
                if det.get("ok") and det.get("items"):
                    res = {"ok": True, "method": "mirage", "candidates": det.get("items"), "ms": det.get("ms"), "resolution": det.get("resolution")}
        if not res.get("ok"):
            return {"ok": False, "status": "no_target", "reason": "no target", **res}
        candidates = res.get("candidates") or []
        if not candidates:
            return {"ok": False, "status": "no_target", "reason": "no target", **res}
        top = candidates[0]
        top_score = float(top.get("score", 0) or 0)
        second_score = float(candidates[1].get("score", 0) or 0) if len(candidates) > 1 else 0.0
        ambiguous = len(candidates) > 1 and (top_score - second_score) < 0.15
        low_conf = top_score < max(0.5, float(min_score))
        if act != "move" and (ambiguous or low_conf):
            return {"ok": False, "status": "needs_human", "reason": "ambiguous or low-confidence target", "target": top, "confidence": top_score, "ambiguous": ambiguous, "candidates": candidates[:5], "method": res.get("method"), "ms": res.get("ms"), "resolution": res.get("resolution")}
        x, y = int(top["cx"]), int(top["cy"])
        did = act
        if act == "move":
            if human: _human_move(x, y, duration=float(duration))
            else:
                try: _xinput("move", str(x), str(y))
                except Exception: _docker(["xdotool", "mousemove", str(x), str(y)], timeout=15)
        elif act == "double":
            if human: _human_move(x, y, duration=float(duration))
            try:
                _xinput("click", str(x), str(y), "1"); _xinput("click", str(x), str(y), "1")
            except Exception:
                _docker(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", "2", "1"], timeout=15)
        elif act == "right":
            if human: _human_move(x, y, duration=float(duration))
            try: _xinput("click", str(x), str(y), "3")
            except Exception: _docker(["xdotool", "mousemove", str(x), str(y), "click", "3"], timeout=15)
        else:
            if human: _human_move(x, y, duration=float(duration))
            b = {"left": "1", "right": "3", "middle": "2"}[button]
            try: _xinput("click", str(x), str(y), b)
            except Exception: _docker(["xdotool", "mousemove", str(x), str(y), "click", "1"], timeout=15)
            did = "click"
        verified = True
        verify_detail = {}
        try:
            pos = desktop_mouse_position()
            dx, dy = abs(int(pos.get("x", 0)) - x), abs(int(pos.get("y", 0)) - y)
            verified = dx <= 15 and dy <= 15
            verify_detail = {"mouse": pos, "dx": dx, "dy": dy}
        except Exception as e:
            verified = False
            verify_detail = {"error": str(e)[:200]}
        return {"ok": bool(verified), "status": "ok" if verified else "verify_failed", "action": did, "x": x, "y": y, "target": top, "confidence": top_score, "ambiguous": ambiguous, "method": res.get("method"), "ms": res.get("ms"), "resolution": res.get("resolution"), "human": bool(human), "verified": verified, "verify": verify_detail}
    return _tool("desktop_fast_action", args, run)


@mcp.tool(description="List files under allowed roots (/config, /home/abc, /tmp) in the desktop container.")
def desktop_list_files(path: str = "/config", limit: int = 200) -> Any:
    args = {"path": path, "limit": limit}
    def run():
        rp = _resolve_allowed_path(path)
        lim = _clamp_int("limit", limit, 1, 2000)
        p = _docker_sh(f"find {json.dumps(rp)} -mindepth 1 -maxdepth 2 -printf '%y %p\\n' 2>&1 | head -n {lim}", timeout=20)
        items = []
        for line in (p.stdout or "").splitlines()[:lim]:
            if not line.strip():
                continue
            kind, _, fp = line.partition(" ")
            items.append({"type": "dir" if kind == "d" else "file", "path": fp})
        return {"ok": True, "status": "ok", "path": rp, "items": items}
    return _tool("desktop_list_files", args, run)


@mcp.tool(description="Read a text file from allowed roots in the desktop container. Max 1MB.")
def desktop_read_file_text(path: str, max_bytes: int = 200000) -> Any:
    args = {"path": path, "max_bytes": max_bytes}
    def run():
        rp = _resolve_allowed_path(path)
        mb = _clamp_int("max_bytes", max_bytes, 1, 1000000)
        p = _docker_sh(f"test -f {json.dumps(rp)} && head -c {mb} {json.dumps(rp)}", timeout=20)
        if p.returncode != 0:
            raise ValueError("file not found or not readable")
        return {"ok": True, "status": "ok", "path": rp, "content": p.stdout}
    return _tool("desktop_read_file_text", args, run)


@mcp.tool(description="Write a text file under allowed roots in the desktop container (temp-then-move).")
def desktop_write_file_text(path: str, content: str, append: bool = False) -> Any:
    args = {"path": path, "content_len": len(content) if isinstance(content, str) else None, "append": append}
    def run():
        if not isinstance(content, str):
            raise ValueError("content must be string")
        if len(content) > 1000000:
            raise ValueError("content too large")
        rp = _resolve_allowed_path(path)
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        op = ">>" if append else ">"
        script = (
            f"tmp=$(mktemp /tmp/kde_write.XXXXXX); "
            f"python3 -c \"import base64,sys; open(sys.argv[1],'wb').write(base64.b64decode(sys.argv[2]))\" \"$tmp\" {json.dumps(encoded)} && "
            f"mkdir -p $(dirname {json.dumps(rp)}) && cat \"$tmp\" {op} {json.dumps(rp)} && rm -f \"$tmp\""
        )
        p = _docker_sh(script, timeout=30)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "write failed")[-400:])
        return {"ok": True, "status": "ok", "path": rp, "bytes": len(content)}
    return _tool("desktop_write_file_text", args, run)


@mcp.tool(description="Run recent action audit log entries from .kilo/runs.")
def desktop_run_log(limit: int = 50) -> Any:
    args = {"limit": limit}
    def run():
        lim = _clamp_int("limit", limit, 1, 500)
        if not _RUN_LOG.exists():
            return {"ok": True, "status": "ok", "entries": [], "path": str(_RUN_LOG)}
        lines = _RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-lim:]
        entries = []
        for ln in lines:
            try:
                entries.append(json.loads(ln))
            except Exception:
                pass
        return {"ok": True, "status": "ok", "count": len(entries), "entries": entries, "path": str(_RUN_LOG)}
    return _tool("desktop_run_log", args, run)


# --- Workflow recording/replay (deterministic, auto-exec when matched) ---
import hashlib, re
from pathlib import Path

WORKFLOW_DIR = Path(__file__).resolve().parent / ".kilo" / "workflows"
WORKFLOW_DIR.mkdir(parents=True, exist_ok=True)


def _wf_slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    s = s[:80] or "workflow"
    h = hashlib.sha1((name or "").encode("utf-8")).hexdigest()[:8]
    return f"{s}-{h}"


def _wf_norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())).strip()


def _wf_path(name: str) -> Path:
    return WORKFLOW_DIR / f"{_wf_slug(name)}.json"


def _wf_load_all() -> list[dict[str, Any]]:
    items = []
    for p in sorted(WORKFLOW_DIR.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                obj["_file"] = str(p)
                items.append(obj)
        except Exception:
            pass
    return items


def _wf_find(command: str) -> dict[str, Any] | None:
    q = _wf_norm(command)
    if not q:
        return None
    best = None
    for wf in _wf_load_all():
        name = _wf_norm(str(wf.get("name", "")))
        cmd = _wf_norm(str(wf.get("command", "")))
        aliases = [_wf_norm(str(a)) for a in (wf.get("aliases") or []) if isinstance(a, str)]
        candidates = [n for n in [name, cmd, *aliases] if n]
        for c in candidates:
            if q == c:
                return wf
            if c and (q in c or c in q):
                score = len(c) - abs(len(c) - len(q))
                if best is None or score > best[0]:
                    best = (score, wf)
    return best[1] if best else None


def _wf_save(wf: dict[str, Any]) -> Path:
    name = str(wf.get("name") or wf.get("command") or "workflow")
    p = _wf_path(name)
    wf = dict(wf)
    wf.pop("_file", None)
    p.write_text(json.dumps(wf, indent=2, ensure_ascii=False), encoding="utf-8")
    return p


def _wf_call_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = globals().get(tool)
    if not callable(fn):
        return {"ok": False, "tool": tool, "error": "unknown tool"}
    try:
        target = getattr(fn, "fn", fn)
        res = target(**(args or {}))
        if hasattr(res, "data") and hasattr(res, "_format"):
            return {"ok": True, "tool": tool, "result": {"image": True, "bytes": len(getattr(res, 'data', b''))}}
        ok = bool(res.get("ok", res.get("status") not in ("error", "needs_human"))) if isinstance(res, dict) else True
        return {"ok": ok, "tool": tool, "result": res}
    except Exception as e:
        return {"ok": False, "tool": tool, "error": str(e)[:300]}


_ALLOWED_WF_TOOLS = {
    "desktop_info","desktop_observe","desktop_mouse_position","desktop_move","desktop_click",
    "desktop_drag","desktop_scroll","desktop_type","desktop_key","desktop_active_window","desktop_windows",
    "desktop_focus_window","desktop_launch","desktop_wait","desktop_clipboard_get","desktop_clipboard_set",
    "desktop_detect_text","desktop_fast_action","desktop_bash"
}


def _wf_verify(verify: dict[str, Any] | None) -> dict[str, Any]:
    if not verify:
        return {"ok": True, "skipped": True}
    vtype = str(verify.get("type", "active_window_contains"))
    if vtype == "active_window_contains":
        needle = str(verify.get("text", "")).lower()
        try:
            w = desktop_active_window()
            if isinstance(w, dict):
                name = str(w.get("name", "")).lower()
            else:
                name = str(w).lower()
            ok = needle in name if needle else True
            return {"ok": ok, "type": vtype, "actual": name, "expected": verify.get("text")}
        except Exception as e:
            return {"ok": False, "type": vtype, "error": str(e)[:300]}
    if vtype == "ocr_contains":
        needle = str(verify.get("text", ""))
        try:
            det = desktop_detect_text(query=needle, max_items=20)
            count = int(det.get("count", 0)) if isinstance(det, dict) else 0
            ok = count > 0
            return {"ok": ok, "type": vtype, "expected": needle, "count": count}
        except Exception as e:
            return {"ok": False, "type": vtype, "error": str(e)[:300]}
    return {"ok": False, "error": f"unknown verify type: {vtype}"}


@mcp.tool(description="List saved deterministic KDE workflows.")
def desktop_workflow_list() -> Any:
    args = {}
    def run():
        items = []
        for wf in _wf_load_all():
            items.append({
                "name": wf.get("name"), "command": wf.get("command"), "verified": bool(wf.get("verified", False)),
                "steps": len(wf.get("steps", [])), "file": wf.get("_file"), "updated_at": wf.get("updated_at"),
            })
        return {"ok": True, "status": "ok", "count": len(items), "workflows": items}
    return _tool("desktop_workflow_list", args, run)


@mcp.tool(description="Run a saved deterministic workflow by name/command. Verified workflows execute directly with no model planning.")
def desktop_workflow_run(command: str, dry_run: bool = False) -> Any:
    args = {"command": command, "dry_run": dry_run}
    def run():
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command required")
        wf = _wf_find(command)
        if not wf:
            return {"ok": False, "status": "not_found", "error": "workflow not found", "command": command}
        if not wf.get("verified", False):
            return {"ok": False, "status": "not_verified", "error": "workflow not verified", "workflow": wf.get("name")}
        steps = wf.get("steps", [])
        if dry_run:
            return {"ok": True, "status": "ok", "dry_run": True, "workflow": wf.get("name"), "steps": steps}
        results = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                return {"ok": False, "status": "error", "error_code": "invalid_step", "error": "invalid step", "step": i, "results": results}
            tool = str(step.get("tool", ""))
            args_ = step.get("args") or {}
            if tool not in _ALLOWED_WF_TOOLS:
                return {"ok": False, "status": "error", "error_code": "tool_not_allowed", "error": f"tool not allowed: {tool}", "step": i, "results": results}
            r = _wf_call_tool(tool, args_ if isinstance(args_, dict) else {})
            results.append({"step": i, **r})
            if not r.get("ok"):
                return {"ok": False, "status": "error", "error": "step failed", "step": i, "workflow": wf.get("name"), "results": results}
        v = _wf_verify(wf.get("verify") if isinstance(wf.get("verify"), dict) else None)
        return {"ok": bool(v.get("ok")), "status": "ok" if v.get("ok") else "verify_failed", "workflow": wf.get("name"), "steps_executed": len(results), "results": results, "verify": v}
    return _tool("desktop_workflow_run", args, run)


@mcp.tool(description="Delete a saved workflow by name/command.")
def desktop_workflow_delete(command: str) -> Any:
    args = {"command": command}
    def run():
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command required")
        wf = _wf_find(command)
        if not wf:
            return {"ok": False, "status": "not_found", "error": "workflow not found", "command": command}
        p = Path(str(wf.get("_file")))
        if p.exists():
            p.unlink()
        return {"ok": True, "status": "ok", "deleted": str(p), "workflow": wf.get("name")}
    return _tool("desktop_workflow_delete", args, run)


@mcp.tool(description="Execute deterministic steps and auto-record as verified workflow on success. Used for repeatable desktop actions.")
def desktop_sequence(command: str, steps: list[dict[str, Any]], record_on_success: bool = True, verify: dict[str, Any] | None = None, name: str | None = None) -> Any:
    args = {"command": command, "steps": len(steps) if isinstance(steps, list) else None, "record_on_success": record_on_success, "verify": verify, "name": name}
    def run():
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command required")
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps required")
        if len(steps) > 50:
            raise ValueError("too many steps")
        results = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                return {"ok": False, "status": "error", "error_code": "invalid_step", "error": "invalid step", "step": i, "results": results}
            tool = str(step.get("tool", ""))
            args_ = step.get("args") or {}
            if tool not in _ALLOWED_WF_TOOLS:
                return {"ok": False, "status": "error", "error_code": "tool_not_allowed", "error": f"tool not allowed: {tool}", "step": i, "results": results}
            r = _wf_call_tool(tool, args_ if isinstance(args_, dict) else {})
            results.append({"step": i, **r})
            if not r.get("ok"):
                return {"ok": False, "status": "error", "error": "step failed", "step": i, "results": results, "recorded": False}
        v = _wf_verify(verify if isinstance(verify, dict) else None)
        ok = bool(v.get("ok"))
        recorded = None
        if ok and record_on_success:
            wf = {
                "name": name or command,
                "command": command,
                "verified": True,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "steps": steps,
                "verify": verify,
            }
            p = _wf_save(wf)
            recorded = str(p)
        return {"ok": ok, "status": "ok" if ok else "verify_failed", "command": command, "steps_executed": len(results), "results": results, "verify": v, "recorded": recorded}
    return _tool("desktop_sequence", args, run)


@mcp.tool(description="Run command by saved workflow first. If a verified workflow matches, executes it immediately. Otherwise returns not_found.")
def desktop_do(command: str, dry_run: bool = False) -> Any:
    args = {"command": command, "dry_run": dry_run}
    def run():
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command required")
        wf = _wf_find(command)
        if wf and wf.get("verified", False):
            r = desktop_workflow_run(command, dry_run=dry_run)
            if isinstance(r, dict):
                r["source"] = "workflow"
            return r
        return {"ok": False, "status": "not_found", "source": "none", "error": "no verified workflow matched", "command": command}
    return _tool("desktop_do", args, run)


if __name__ == "__main__":
    mcp.run()
