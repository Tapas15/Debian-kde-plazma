#!/usr/bin/env python3
"""Sandbar-style desktop control API for debian-kde (X11/:1).

Bearer SANDBAR_TOKEN/KDE_CONTROL_TOKEN required for control endpoints (except /health).
"""
import base64, hmac, json, os, re, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DISPLAY = os.environ.get("DISPLAY", ":1")
MAX_BODY = 1024 * 1024
MAX_OUTPUT = 100 * 1024
KEY_RE = re.compile(r"^[A-Za-z0-9_+]+$")
SHOT = "/tmp/.kde-shot.png"
SHOT_LOCK = threading.Lock()
CAPS = ["screenshot","click","type","key","scroll","bash","mouse","move","drag","windows","active_window","focus_window","launch","clipboard","wait"]


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def env():
    e = os.environ.copy()
    e["DISPLAY"] = DISPLAY
    return e


def trunc(v):
    if v is None:
        return ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", errors="replace")
    b = v.encode("utf-8")
    return v if len(b) <= MAX_OUTPUT else b[:MAX_OUTPUT].decode("utf-8", errors="ignore") + "\n[truncated]"


def gui(argv, timeout=15):
    try:
        p = subprocess.run(argv, env=env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise APIError(504, "Desktop command timed out.") from e
    except OSError as e:
        raise APIError(500, f"Desktop command could not start: {e}") from e
    if p.returncode != 0:
        detail = trunc(p.stderr).strip()
        raise APIError(500, f"Desktop command failed.{(' ' + detail) if detail else ''}")
    return p


def req_int(body, name, minimum=None, maximum=None):
    v = body.get(name)
    if isinstance(v, bool) or not isinstance(v, int):
        raise APIError(400, f'"{name}" must be an integer.')
    if minimum is not None and v < minimum:
        raise APIError(400, f'"{name}" must be at least {minimum}.')
    if maximum is not None and v > maximum:
        raise APIError(400, f'"{name}" must be at most {maximum}.')
    return v


def req_str(body, name):
    v = body.get(name)
    if not isinstance(v, str):
        raise APIError(400, f'"{name}" must be a string.')
    return v


class Handler(BaseHTTPRequestHandler):
    server_version = "KDEControl/1.0"
    def log_message(self, *_): return

    def send_json(self, status, payload):
        data = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def err(self, status, message):
        self.send_json(status, {"error": message})

    def path_only(self):
        return urlparse(self.path).path

    def auth(self):
        token = os.environ.get("SANDBAR_TOKEN") or os.environ.get("KDE_CONTROL_TOKEN")
        if not token:
            self.err(403, "Control API disabled. Set SANDBAR_TOKEN or KDE_CONTROL_TOKEN.")
            return False
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if not supplied or not hmac.compare_digest(supplied, token):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer realm="kde-control"')
            body = b'{"error":"Unauthorized."}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def body(self):
        n = self.headers.get("Content-Length")
        if n is None:
            raise APIError(411, "Content-Length required.")
        try:
            n = int(n)
        except ValueError as e:
            raise APIError(400, "Invalid Content-Length.") from e
        if n < 0 or n > MAX_BODY:
            raise APIError(413, "Body too large.")
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise APIError(400, "Invalid JSON body.") from e
        if not isinstance(obj, dict):
            raise APIError(400, "Body must be JSON object.")
        return obj

    def do_GET(self):
        p = self.path_only()
        if p == "/health":
            return self.send_json(200, {"status": "ok"})
        if not self.auth():
            return
        try:
            if p == "/info":
                geo = gui(["xdotool", "getdisplaygeometry"]).stdout.strip().split()
                self.send_json(200, {"display": DISPLAY, "resolution": {"width": int(geo[0]), "height": int(geo[1])}, "capabilities": CAPS})
            elif p == "/screenshot":
                with SHOT_LOCK:
                    gui(["scrot", "-o", SHOT], timeout=30)
                    with open(SHOT, "rb") as f:
                        img = f.read()
                self.send_json(200, {"image": base64.b64encode(img).decode(), "format": "png"})
            elif p == "/mouse":
                out = gui(["xdotool", "getmouselocation", "--shell"]).stdout
                vals = {}
                for line in out.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        if k in ("X","Y"):
                            vals[k.lower()] = int(v)
                self.send_json(200, {"x": vals.get("x",0), "y": vals.get("y",0)})
            elif p == "/window/active":
                wid = gui(["xdotool", "getactivewindow"]).stdout.strip()
                name = gui(["xdotool", "getwindowname", wid]).stdout.rstrip("\n")
                pid = gui(["xdotool", "getwindowpid", wid]).stdout.strip()
                geo = gui(["xdotool", "getwindowgeometry", "--shell", wid]).stdout
                g = {}
                for line in geo.splitlines():
                    if "=" in line:
                        k,v = line.split("=",1)
                        g[k] = int(v) if v.lstrip("-").isdigit() else v
                self.send_json(200, {"id": wid, "name": name, "pid": int(pid), "geometry": g})
            elif p == "/windows":
                p1 = subprocess.run(["bash","-lc","xdotool search --onlyvisible --name '' 2>/dev/null | head -50"], env=env(), capture_output=True, text=True)
                wins = []
                for wid in p1.stdout.splitlines():
                    wid = wid.strip()
                    if not wid.isdigit():
                        continue
                    try:
                        name = gui(["xdotool","getwindowname",wid]).stdout.rstrip("\n")
                        pid = gui(["xdotool","getwindowpid",wid]).stdout.strip()
                        wins.append({"id": wid, "name": name, "pid": int(pid)})
                    except Exception:
                        pass
                self.send_json(200, {"windows": wins})
            elif p == "/clipboard":
                p1 = subprocess.run(["bash","-lc","xclip -selection clipboard -o 2>/dev/null || xsel --clipboard --output 2>/dev/null || true"], env=env(), capture_output=True, text=True)
                self.send_json(200, {"text": trunc(p1.stdout)})
            elif p == "/observe":
                geo = gui(["xdotool","getdisplaygeometry"]).stdout.strip().split()
                mouse_out = gui(["xdotool","getmouselocation","--shell"]).stdout
                mv = {}
                for line in mouse_out.splitlines():
                    if "=" in line:
                        k,v = line.split("=",1)
                        if k in ("X","Y"): mv[k.lower()] = int(v)
                wid = gui(["xdotool","getactivewindow"]).stdout.strip()
                name = gui(["xdotool","getwindowname",wid]).stdout.rstrip("\n")
                pid = gui(["xdotool","getwindowpid",wid]).stdout.strip()
                self.send_json(200, {"display": DISPLAY, "resolution": {"width": int(geo[0]), "height": int(geo[1])},
                                     "mouse": {"x": mv.get("x",0), "y": mv.get("y",0)},
                                     "active_window": {"id": wid, "name": name, "pid": int(pid)}})
            else:
                raise APIError(404, "Not found.")
        except APIError as e:
            self.err(e.status, e.message)

    def do_POST(self):
        if not self.auth():
            return
        try:
            body = self.body()
            p = self.path_only()
            if p == "/click":
                x,y = req_int(body,"x"), req_int(body,"y")
                button = body.get("button","left")
                buttons = {"left":"1","right":"3","middle":"2","double":"1"}
                if button not in buttons: raise APIError(400,'button invalid')
                gui(["xdotool","mousemove",str(x),str(y)])
                gui(["xdotool","click","--repeat","2" if button=="double" else "1",buttons[button]])
                self.send_json(200,{"status":"ok"})
            elif p == "/move":
                x,y = req_int(body,"x"), req_int(body,"y")
                gui(["xdotool","mousemove",str(x),str(y)])
                self.send_json(200,{"status":"ok"})
            elif p == "/drag":
                fx,fy,tx,ty = req_int(body,"from_x"), req_int(body,"from_y"), req_int(body,"to_x"), req_int(body,"to_y")
                b = {"left":"1","middle":"2","right":"3"}.get(body.get("button","left"),"1")
                gui(["xdotool","mousemove",str(fx),str(fy),"mousedown",b,"mousemove",str(tx),str(ty),"mouseup",b])
                self.send_json(200,{"status":"ok"})
            elif p == "/type":
                text = req_str(body,"text")
                gui(["xdotool","type","--delay","12","--",text])
                self.send_json(200,{"status":"ok"})
            elif p == "/key":
                key = req_str(body,"key")
                if not KEY_RE.fullmatch(key): raise APIError(400,'"key" invalid')
                gui(["xdotool","key","--",key])
                self.send_json(200,{"status":"ok"})
            elif p == "/scroll":
                x,y = req_int(body,"x"), req_int(body,"y")
                amount = req_int(body,"amount",1,20)
                direction = body.get("direction")
                btn = {"up":"4","down":"5","left":"6","right":"7"}.get(direction)
                if not btn: raise APIError(400,'direction invalid')
                gui(["xdotool","mousemove",str(x),str(y)])
                gui(["xdotool","click","--repeat",str(amount),btn])
                self.send_json(200,{"status":"ok"})
            elif p == "/window/focus":
                wid = body.get("id")
                name = body.get("name")
                if wid:
                    gui(["xdotool","windowactivate","--sync",str(wid)])
                    self.send_json(200,{"status":"ok","id":str(wid)})
                elif name:
                    out = gui(["xdotool","search","--name","--onlyvisible",str(name)]).stdout.splitlines()[0].strip()
                    gui(["xdotool","windowactivate","--sync",out])
                    self.send_json(200,{"status":"ok","id":out,"name":name})
                else:
                    raise APIError(400,'id or name required')
            elif p == "/launch":
                cmd = req_str(body,"command")
                p1 = subprocess.run(["bash","-lc", f"nohup bash -lc {json.dumps(cmd)} >/tmp/kde-launch.log 2>&1 & echo $!"], env=env(), capture_output=True, text=True)
                self.send_json(200,{"status":"launched","command":cmd,"pid":p1.stdout.strip()})
            elif p == "/clipboard":
                text = req_str(body,"text")
                p1 = subprocess.run(["bash","-lc","xclip -selection clipboard"], env=env(), input=text, capture_output=True, text=True)
                if p1.returncode != 0:
                    subprocess.run(["bash","-lc","xsel --clipboard --input"], env=env(), input=text, capture_output=True, text=True)
                self.send_json(200,{"status":"ok"})
            elif p == "/bash":
                cmd = req_str(body,"command")
                timeout = req_int(body,"timeout",1,120)
                try:
                    p2 = subprocess.run(["bash","-lc",cmd], env=env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, check=False)
                    self.send_json(200,{"stdout":trunc(p2.stdout),"stderr":trunc(p2.stderr),"exit_code":p2.returncode})
                except subprocess.TimeoutExpired as e:
                    self.send_json(200,{"stdout":trunc(e.stdout),"stderr":trunc(e.stderr)+"\nTimed out.","exit_code":124})
            elif p == "/wait":
                s = float(body.get("seconds",1))
                s = max(0.0, min(s, 30.0))
                time.sleep(s)
                self.send_json(200,{"status":"ok","waited":s})
            else:
                raise APIError(404,"Not found.")
        except APIError as e:
            self.err(e.status,e.message)


if __name__ == "__main__":
    port = int(os.environ.get("CONTROL_PORT","8080"))
    ThreadingHTTPServer(("0.0.0.0",port), Handler).serve_forever()
