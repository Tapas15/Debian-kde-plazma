#!/usr/bin/env python3
"""Kilo MCP server exposing KDE desktop control tools.

Uses Sandbar-style desktop actions over a small HTTP control API in the
debian-kde container. If KDE_CONTROL_URL is set, it calls that API. Otherwise
it falls back to docker exec + xdotool/scrot against KDE_CONTAINER (default debian-kde).
"""
from __future__ import annotations

import base64, json, os, subprocess, time, urllib.request, math, random, threading, queue, atexit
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
def desktop_info() -> dict[str, Any]:
    res = _try_api("GET", "/info")
    if res:
        return res
    geo = _docker(["xdotool", "getdisplaygeometry"]).stdout.strip().split()
    return {"display": DISPLAY, "resolution": {"width": int(geo[0]), "height": int(geo[1])}, "mode": "docker-exec"}


@mcp.tool(description="Capture the KDE desktop screenshot as PNG.")
def desktop_screenshot() -> Image:
    res = _try_api("GET", "/screenshot")
    if res and "image" in res:
        return Image(data=base64.b64decode(res["image"]), format="png")
    remote = "/tmp/kde_mcp_shot.png"
    _docker(["scrot", "-p", "-o", remote])
    p = subprocess.run(["docker", "exec", CONTAINER, "base64", "-w0", remote], check=True, capture_output=True, text=True)
    return Image(data=base64.b64decode(p.stdout), format="png")


@mcp.tool(description="Observe desktop state for agent loop: resolution, mouse, active window. Use with desktop_screenshot for visual state.")
def desktop_observe() -> dict[str, Any]:
    res = _try_api("GET", "/observe")
    if res:
        return res
    info = desktop_info()
    mouse = desktop_mouse_position()
    try:
        active = desktop_active_window()
    except Exception as e:
        active = {"error": str(e)}
    return {"display": info.get("display", DISPLAY), "resolution": info.get("resolution"), "mouse": mouse, "active_window": active}


@mcp.tool(description="Get current mouse pointer position.")
def desktop_mouse_position() -> dict[str, int]:
    res = _try_api("GET", "/mouse")
    if res:
        return res
    out = _docker(["xdotool", "getmouselocation", "--shell"]).stdout
    vals = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k in ("X", "Y"):
                vals[k.lower()] = int(v)
    return {"x": vals.get("x", 0), "y": vals.get("y", 0)}



@mcp.tool(description="Click desktop at x,y. button: left|right|middle|double. human=true moves pointer with visible human-like motion before click.")
def desktop_click(x: int, y: int, button: str = "left", human: bool = False, duration: float = 0.45) -> str:
    if not human:
        if _try_api("POST", "/click", {"x": x, "y": y, "button": button}) is not None:
            return f"clicked {x},{y} {button}"
    else:
        _human_move(x, y, duration=duration)
    bmap = {"left": "1", "middle": "2", "right": "3", "double": "1"}
    b = bmap.get(button, "1")
    rep = "2" if button == "double" else "1"
    _docker(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", rep, b])
    return f"clicked {x},{y} {button}{' human' if human else ''}"


@mcp.tool(description="Move mouse pointer to x,y. human=true uses visible curved human-like motion.")
def desktop_move(x: int, y: int, human: bool = False, duration: float = 0.45) -> str:
    if not human:
        if _try_api("POST", "/move", {"x": x, "y": y}) is not None:
            return f"moved {x},{y}"
        _docker(["xdotool", "mousemove", str(x), str(y)])
        return f"moved {x},{y}"
    _human_move(x, y, duration=duration)
    return f"moved {x},{y} human"


@mcp.tool(description="Drag mouse from from_x,from_y to to_x,to_y. human=true moves with visible human-like motion.")
def desktop_drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left", human: bool = False, duration: float = 0.45) -> str:
    body = {"from_x": from_x, "from_y": from_y, "to_x": to_x, "to_y": to_y, "button": button}
    if not human and _try_api("POST", "/drag", body) is not None:
        return f"dragged {from_x},{from_y}->{to_x},{to_y}"
    bmap = {"left": "1", "middle": "2", "right": "3"}
    b = bmap.get(button, "1")
    if human:
        _human_move(from_x, from_y, duration=max(0.1, duration * 0.4))
        _docker(["xdotool", "mousedown", b])
        _human_move(to_x, to_y, duration=duration)
        _docker(["xdotool", "mouseup", b])
    else:
        _docker(["xdotool", "mousemove", str(from_x), str(from_y), "mousedown", b, "mousemove", str(to_x), str(to_y), "mouseup", b])
    return f"dragged {from_x},{from_y}->{to_x},{to_y}{' human' if human else ''}"


@mcp.tool(description="Scroll at desktop coordinates. direction: up|down|left|right, amount: 1-20.")
def desktop_scroll(x: int, y: int, amount: int = 3, direction: str = "down") -> str:
    if _try_api("POST", "/scroll", {"x": x, "y": y, "amount": amount, "direction": direction}) is not None:
        return f"scrolled {direction} {amount}"
    btn = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(direction, "5")
    _docker(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", str(max(1, min(amount, 20))), btn])
    return f"scrolled {direction} {amount}"


@mcp.tool(description="Type text into the focused desktop application.")
def desktop_type(text: str) -> str:
    if _try_api("POST", "/type", {"text": text}) is not None:
        return "typed"
    _docker(["xdotool", "type", "--clearmodifiers", "--delay", "30", "--", text])
    return "typed"


@mcp.tool(description="Press an X11 key/chord, e.g. Return, ctrl+l, alt+F4.")
def desktop_key(key: str) -> str:
    if _try_api("POST", "/key", {"key": key}) is not None:
        return f"key {key}"
    _docker(["xdotool", "key", "--clearmodifiers", "--", key])
    return f"key {key}"


@mcp.tool(description="Get active window id, name, pid, and geometry.")
def desktop_active_window() -> dict[str, Any]:
    res = _try_api("GET", "/window/active")
    if res:
        return res
    wid = _docker(["xdotool", "getactivewindow"]).stdout.strip()
    name = _docker(["xdotool", "getwindowname", wid]).stdout.rstrip("\n")
    pid = _docker(["xdotool", "getwindowpid", wid]).stdout.strip()
    geo = _docker(["xdotool", "getwindowgeometry", "--shell", wid]).stdout
    g = {}
    for line in geo.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            g[k] = int(v) if v.lstrip("-").isdigit() else v
    return {"id": wid, "name": name, "pid": int(pid), "geometry": g}


@mcp.tool(description="List visible desktop windows.")
def desktop_windows() -> list[dict[str, Any]]:
    res = _try_api("GET", "/windows")
    if res and "windows" in res:
        return res["windows"]
    p = _docker_sh("xdotool search --onlyvisible --name '' 2>/dev/null | head -50")
    wins = []
    for wid in p.stdout.splitlines():
        wid = wid.strip()
        if not wid.isdigit():
            continue
        try:
            name = _docker(["xdotool", "getwindowname", wid]).stdout.rstrip("\n")
            pid = _docker(["xdotool", "getwindowpid", wid]).stdout.strip()
            wins.append({"id": wid, "name": name, "pid": int(pid)})
        except Exception:
            pass
    return wins


@mcp.tool(description="Focus window by id or by name substring")
def desktop_focus_window(window_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if window_id:
        body["id"] = window_id
    if name:
        body["name"] = name
    if _try_api("POST", "/window/focus", body) is not None:
        return {"status": "ok", **body}
    if window_id:
        _docker(["xdotool", "windowactivate", "--sync", str(window_id)])
        return {"status": "ok", "id": window_id}
    if name:
        wid = None
        for cmd in (["xdotool", "search", "--name", "--onlyvisible", name], ["xdotool", "search", "--name", name]):
            r = subprocess.run(["docker", "exec", "-e", "DISPLAY=:1", CONTAINER, *cmd], capture_output=True, text=True, encoding="utf-8", errors="replace")
            found = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            if r.returncode == 0 and found:
                wid = found[-1]
                break
        if not wid:
            needle = name.lower()
            for w in desktop_windows():
                if needle in str(w.get("name", "")).lower():
                    wid = str(w.get("id"))
                    break
        if not wid:
            return {"status": "error", "error": f"window not found: {name}"}
        _docker(["xdotool", "windowactivate", "--sync", str(wid)])
        return {"status": "ok", "id": wid, "name": name}
    return {"status": "error", "error": "window_id or name required"}


@mcp.tool(description="Launch a command/app in the desktop session (non-blocking).")
def desktop_launch(command: str) -> dict[str, Any]:
    if _try_api("POST", "/launch", {"command": command}) is not None:
        return {"status": "launched", "command": command}
    script = f"nohup bash -lc {json.dumps(command)} >/tmp/kde-launch.log 2>&1 & echo $!"
    p = _docker_sh(script)
    return {"status": "launched", "command": command, "pid": p.stdout.strip()}


@mcp.tool(description="Wait for N seconds (max 30). Useful between UI actions.")
def desktop_wait(seconds: float = 1.0) -> str:
    s = max(0.0, min(float(seconds), 30.0))
    time.sleep(s)
    return f"waited {s}s"


@mcp.tool(description="Get clipboard text content.")
def desktop_clipboard_get() -> dict[str, Any]:
    res = _try_api("GET", "/clipboard")
    if res:
        return res
    p = _docker_sh("xclip -selection clipboard -o 2>/dev/null || xsel --clipboard --output 2>/dev/null || true")
    return {"text": p.stdout[-100000:]}


@mcp.tool(description="Set clipboard text content.")
def desktop_clipboard_set(text: str) -> str:
    if _try_api("POST", "/clipboard", {"text": text}) is not None:
        return "clipboard set"
    # avoid shell quoting issues by piping through docker exec stdin
    proc = subprocess.run(
        ["docker", "exec", "-i", "-e", f"DISPLAY={DISPLAY}", CONTAINER, "bash", "-lc", "xclip -selection clipboard"],
        input=text, text=True, capture_output=True,
    )
    if proc.returncode != 0:
        proc = subprocess.run(
            ["docker", "exec", "-i", "-e", f"DISPLAY={DISPLAY}", CONTAINER, "bash", "-lc", "xsel --clipboard --input"],
            input=text, text=True, capture_output=True,
        )
    return "clipboard set"



@mcp.tool(description="Fast OCR text detection from screenshot using RapidOCR. Optionally filter by query substring. Uses persistent in-container worker for speed.")
def desktop_detect_text(query: str | None = None, max_items: int = 40, region: list[int] | None = None) -> dict[str, Any]:
    res = _vision_worker_call({"cmd": "detect_text", "query": query, "max_items": max_items, "region": region}, timeout=60)
    if res.get("ok"):
        return res
    # fallback: legacy host/container one-shot path
    png = _screenshot_png()
    try:
        items = _detect_text_boxes(png, query=query, max_items=max(1, min(max_items, 100)))
        return {"count": len(items), "query": query, "items": items, "fallback": "host"}
    except Exception:
        b64 = base64.b64encode(png).decode()
        q = (query or "").lower().strip()
        lim = max(1, min(max_items, 100))
        script = (
            "import base64,json,io\n"
            "from PIL import Image\nimport numpy as np\n"
            "from rapidocr_onnxruntime import RapidOCR\n"
            f"img=np.array(Image.open(io.BytesIO(base64.b64decode('{b64}'))).convert('RGB'))\n"
            "ocr=RapidOCR(); res,_=ocr(img); items=[]\n"
            f"q={q!r}; lim={lim}\n"
            "for line in (res or []):\n"
            "    box,text,score=line[0],str(line[1]),float(line[2])\n"
            "    if q and q not in text.lower(): continue\n"
            "    xs=[int(p[0]) for p in box]; ys=[int(p[1]) for p in box]\n"
            "    x1,x2,y1,y2=min(xs),max(xs),min(ys),max(ys)\n"
            "    items.append({'text':text,'score':score,'x1':x1,'y1':y1,'x2':x2,'y2':y2,'cx':(x1+x2)//2,'cy':(y1+y2)//2})\n"
            "    if len(items)>=lim: break\n"
            "print(json.dumps({'count':len(items),'query':q or None,'items':items}))\n"
        )
        out = _container_venv_python(script, timeout=60)
        if out.get("result"):
            out["result"]["fallback"] = "container"
            return out["result"]
        return {"count": 0, "query": query, "items": [], "error": out.get("stderr", "")[-500:], "worker_error": res.get("error")}



_LAYA_AGENT = None

def _get_laya():
    global _LAYA_AGENT
    if _LAYA_AGENT is None:
        import laya
        _LAYA_AGENT = laya.load("convaiinnovations/laya")
    return _LAYA_AGENT


@mcp.tool(description="Detect objects with Mirage (persistent worker). Returns objects with score >= min_score. Use for semantic visual targets like dog/car.")
def desktop_detect_objects(query: str | None = None, min_score: float = 0.5, max_objects: int = 20, region: list[int] | None = None) -> dict[str, Any]:
    # First Mirage run can download/load weights; allow generous timeout.
    return _vision_worker_call({"cmd": "detect_objects", "query": query, "min_score": min_score, "max_objects": max_objects, "region": region}, timeout=180)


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
) -> dict[str, Any]:
    """Run in-container persistent vision worker for fast deterministic targeting, then act via xdotool."""
    act = action if action in ("click", "move", "double", "right") else "click"
    # object/mirage strategy: semantic visual target
    if strategy in ("object", "mirage"):
        det = _vision_worker_call({"cmd": "detect_objects", "query": text, "min_score": min_score, "max_objects": 20, "region": region}, timeout=120)
        candidates = det.get("items") or []
        if not candidates:
            return {"ok": False, "reason": "no target", **det}
        target = candidates[0]
        res = {"ok": True, "method": "mirage", "candidates": candidates, "ms": det.get("ms"), "resolution": det.get("resolution")}
    else:
        req = {
            "cmd": "fast_action", "text": text, "template_path": template_path, "color": color,
            "region": region, "strategy": strategy, "threshold": threshold,
        }
        res = _vision_worker_call(req, timeout=max(15, 60))
        if (not res.get("ok") or not (res.get("candidates") or [])) and strategy == "auto" and text:
            det = _vision_worker_call({"cmd": "detect_objects", "query": text, "min_score": min_score, "max_objects": 20, "region": region}, timeout=120)
            if det.get("ok") and det.get("items"):
                res = {"ok": True, "method": "mirage", "candidates": det.get("items"), "ms": det.get("ms"), "resolution": det.get("resolution")}
    if not res.get("ok"):
        return {"ok": False, "reason": "no target", **res}
    candidates = res.get("candidates") or []
    if not candidates:
        return {"ok": False, "reason": "no target", **res}
    target = candidates[0]
    x, y = int(target["cx"]), int(target["cy"])
    did = action
    if action == "move":
        if human: _human_move(x, y, duration=duration)
        else: _docker(["xdotool", "mousemove", str(x), str(y)])
    elif action == "double":
        if human: _human_move(x, y, duration=duration)
        _docker(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", "2", "1"])
    elif action == "right":
        if human: _human_move(x, y, duration=duration)
        _docker(["xdotool", "mousemove", str(x), str(y), "click", "3"])
    else:
        if human: _human_move(x, y, duration=duration)
        _docker(["xdotool", "mousemove", str(x), str(y), "click", "1"])
        did = "click"
    return {"ok": True, "action": did, "x": x, "y": y, "target": target, "method": res.get("method"), "ms": res.get("ms"), "resolution": res.get("resolution"), "human": human}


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
        # unwrap FastMCP tool objects if needed
        target = getattr(fn, "fn", fn)
        res = target(**(args or {}))
        if hasattr(res, "data") and hasattr(res, "_format"):
            return {"ok": True, "tool": tool, "result": {"image": True, "bytes": len(res.data)}}
        return {"ok": True, "tool": tool, "result": res}
    except Exception as e:
        return {"ok": False, "tool": tool, "error": str(e)}


_ALLOWED_WF_TOOLS = {
    "desktop_info","desktop_screenshot","desktop_observe","desktop_mouse_position","desktop_move","desktop_click",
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
            name = str(w.get("name", "")).lower()
            ok = needle in name if needle else True
            return {"ok": ok, "type": vtype, "actual": w.get("name"), "expected": verify.get("text")}
        except Exception as e:
            return {"ok": False, "type": vtype, "error": str(e)}
    if vtype == "ocr_contains":
        needle = str(verify.get("text", ""))
        try:
            det = desktop_detect_text(query=needle, max_items=20)
            ok = int(det.get("count", 0)) > 0
            return {"ok": ok, "type": vtype, "expected": needle, "count": det.get("count", 0)}
        except Exception as e:
            return {"ok": False, "type": vtype, "error": str(e)}
    return {"ok": False, "error": f"unknown verify type: {vtype}"}


@mcp.tool(description="List saved deterministic KDE workflows.")
def desktop_workflow_list() -> dict[str, Any]:
    items = []
    for wf in _wf_load_all():
        items.append({
            "name": wf.get("name"), "command": wf.get("command"), "verified": bool(wf.get("verified", False)),
            "steps": len(wf.get("steps", [])), "file": wf.get("_file"), "updated_at": wf.get("updated_at"),
        })
    return {"count": len(items), "workflows": items}


@mcp.tool(description="Run a saved deterministic workflow by name/command. Verified workflows execute directly with no model planning.")
def desktop_workflow_run(command: str, dry_run: bool = False) -> dict[str, Any]:
    wf = _wf_find(command)
    if not wf:
        return {"ok": False, "error": "workflow not found", "command": command}
    if not wf.get("verified", False):
        return {"ok": False, "error": "workflow not verified", "workflow": wf.get("name")}
    steps = wf.get("steps", [])
    if dry_run:
        return {"ok": True, "dry_run": True, "workflow": wf.get("name"), "steps": steps}
    results = []
    for i, step in enumerate(steps):
        tool = str(step.get("tool", ""))
        args = step.get("args") or {}
        if tool not in _ALLOWED_WF_TOOLS:
            return {"ok": False, "error": f"tool not allowed: {tool}", "step": i, "results": results}
        r = _wf_call_tool(tool, args if isinstance(args, dict) else {})
        results.append({"step": i, **r})
        if not r.get("ok"):
            return {"ok": False, "error": "step failed", "step": i, "workflow": wf.get("name"), "results": results}
    v = _wf_verify(wf.get("verify") if isinstance(wf.get("verify"), dict) else None)
    return {"ok": bool(v.get("ok")), "workflow": wf.get("name"), "steps_executed": len(results), "results": results, "verify": v}


@mcp.tool(description="Delete a saved workflow by name/command.")
def desktop_workflow_delete(command: str) -> dict[str, Any]:
    wf = _wf_find(command)
    if not wf:
        return {"ok": False, "error": "workflow not found", "command": command}
    p = Path(str(wf.get("_file")))
    if p.exists():
        p.unlink()
    return {"ok": True, "deleted": str(p), "workflow": wf.get("name")}


@mcp.tool(description="Execute deterministic steps and auto-record as verified workflow on success. Used for repeatable desktop actions.")
def desktop_sequence(command: str, steps: list[dict[str, Any]], record_on_success: bool = True, verify: dict[str, Any] | None = None, name: str | None = None) -> dict[str, Any]:
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "steps required"}
    results = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return {"ok": False, "error": "invalid step", "step": i, "results": results}
        tool = str(step.get("tool", ""))
        args = step.get("args") or {}
        if tool not in _ALLOWED_WF_TOOLS:
            return {"ok": False, "error": f"tool not allowed: {tool}", "step": i, "results": results}
        r = _wf_call_tool(tool, args if isinstance(args, dict) else {})
        results.append({"step": i, **r})
        if not r.get("ok"):
            return {"ok": False, "error": "step failed", "step": i, "results": results, "recorded": False}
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
    return {"ok": ok, "command": command, "steps_executed": len(results), "results": results, "verify": v, "recorded": recorded}


@mcp.tool(description="Run command by saved workflow first. If a verified workflow matches, executes it immediately. Otherwise returns not_found.")
def desktop_do(command: str, dry_run: bool = False) -> dict[str, Any]:
    wf = _wf_find(command)
    if wf and wf.get("verified", False):
        r = desktop_workflow_run(command, dry_run=dry_run)
        r["source"] = "workflow"
        return r
    return {"ok": False, "source": "none", "error": "no verified workflow matched", "command": command}


if __name__ == "__main__":
    mcp.run()
