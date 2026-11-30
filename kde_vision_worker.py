#!/usr/bin/env python3
"""Persistent KDE vision/action worker. Runs inside debian-kde container.
Reads JSON lines from stdin, writes JSON lines to stdout.
Keeps RapidOCR and Mirage loaded for fast repeated detection.
"""
import base64, io, json, os, subprocess, sys, time, traceback

os.environ.setdefault("DISPLAY", ":1")
os.environ.setdefault("HF_HOME", "/config/.cache/huggingface")
os.environ.setdefault("XDG_CACHE_HOME", "/config/.cache")

_OCR = None
_MIRAGE = None


def get_ocr():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


def get_mirage():
    global _MIRAGE
    if _MIRAGE is None:
        import cactus
        _MIRAGE = cactus.Mirage()
    return _MIRAGE


def capture(region=None):
    path = "/tmp/kde_worker_shot.png"
    subprocess.run(["scrot", "-o", path], check=True, capture_output=True)
    from PIL import Image
    import numpy as np
    img = np.array(Image.open(path).convert("RGB"))
    h, w = img.shape[:2]
    if region and len(region) == 4:
        x1, y1, x2, y2 = [int(v) for v in region]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        return img, w, h, (x1, y1, x2, y2), img[y1:y2, x1:x2]
    return img, w, h, (0, 0, w, h), img


def detect_text(req):
    t0 = time.time()
    query = (req.get("query") or "").lower().strip()
    max_items = max(1, min(int(req.get("max_items", 40)), 100))
    region = req.get("region")
    img, w, h, (rx1, ry1, rx2, ry2), roi = capture(region)
    ocr = get_ocr()
    res, _ = ocr(roi)
    items = []
    for line in (res or []):
        box, text, score = line[0], str(line[1]), float(line[2])
        if query and query not in text.lower():
            continue
        xs = [int(p[0]) for p in box]
        ys = [int(p[1]) for p in box]
        x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
        items.append({
            "text": text, "score": score,
            "x1": rx1 + x1, "y1": ry1 + y1, "x2": rx1 + x2, "y2": ry1 + y2,
            "cx": rx1 + (x1 + x2) // 2, "cy": ry1 + (y1 + y2) // 2,
        })
        if len(items) >= max_items:
            break
    return {"ok": True, "count": len(items), "query": req.get("query"), "items": items,
            "resolution": {"width": w, "height": h}, "ms": int((time.time() - t0) * 1000)}


def fast_action(req):
    t0 = time.time()
    text = req.get("text")
    template_path = req.get("template_path")
    color = req.get("color")
    region = req.get("region")
    strategy = req.get("strategy", "auto")
    threshold = float(req.get("threshold", 0.8))
    img, w, h, (rx1, ry1, rx2, ry2), roi = capture(region)
    rh, rw = roi.shape[:2]
    candidates = []
    method = None

    def add(x, y, score, src, label="", box=None):
        c = {"cx": int(x), "cy": int(y), "score": float(score), "source": src, "label": label}
        if box:
            c["box"] = box
        candidates.append(c)

    if template_path and strategy in ("auto", "template"):
        try:
            import cv2
            tmpl = cv2.imread(template_path, cv2.IMREAD_COLOR)
            if tmpl is not None:
                tr = cv2.cvtColor(roi[:, :, ::-1], cv2.COLOR_BGR2RGB)
                tb = cv2.cvtColor(tmpl, cv2.COLOR_BGR2RGB)
                res = cv2.matchTemplate(tr, tb, cv2.TM_CCOEFF_NORMED)
                _, maxv, _, maxloc = cv2.minMaxLoc(res)
                if maxv >= threshold:
                    th, tw = tb.shape[:2]
                    add(rx1 + maxloc[0] + tw // 2, ry1 + maxloc[1] + th // 2, maxv, "template", os.path.basename(template_path))
                    method = "template"
        except Exception:
            pass

    if not candidates and text and strategy in ("auto", "text"):
        try:
            ocr = get_ocr()
            res, _ = ocr(roi)
            q = text.lower().strip()
            best = None
            for line in (res or []):
                box, t, score = line[0], str(line[1]), float(line[2])
                tl = t.lower()
                if q not in tl:
                    continue
                xs = [int(p[0]) for p in box]
                ys = [int(p[1]) for p in box]
                x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
                cx, cy = rx1 + (x1 + x2) // 2, ry1 + (y1 + y2) // 2
                rank = (0 if tl == q else 1 if tl.startswith(q) else 2, -score)
                cand = (rank, {"cx": cx, "cy": cy, "score": score, "source": "ocr", "label": t, "box": [rx1 + x1, ry1 + y1, rx1 + x2, ry1 + y2]})
                if best is None or cand[0] < best[0]:
                    best = cand
            if best:
                candidates.append(best[1])
                method = "ocr"
        except Exception:
            pass

    if not candidates and (color or strategy == "color"):
        try:
            import numpy as np
            c = (color or "").lower().strip()
            R, G, B = roi[:, :, 0].astype(np.int16), roi[:, :, 1].astype(np.int16), roi[:, :, 2].astype(np.int16)
            mask = None
            if c.startswith("#") and len(c) == 7:
                hr, hg, hb = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
                mask = (np.abs(R - hr) < 45) & (np.abs(G - hg) < 45) & (np.abs(B - hb) < 45)
            elif c == "blue":
                mask = (B > 170) & (R < 130) & (G > 70) & (G < 190)
            elif c == "red":
                mask = (R > 170) & (G < 120) & (B < 120)
            elif c == "green":
                mask = (G > 150) & (R < 140) & (B < 140)
            elif c == "white":
                mask = (R > 240) & (G > 240) & (B > 240)
            if mask is not None:
                ys, xs = np.where(mask)
                if len(xs) > 20:
                    bx, by = xs // 16, ys // 16
                    bins = {}
                    for x, y, bbx, bby in zip(xs, ys, bx, by):
                        k = (int(bbx), int(bby))
                        bins.setdefault(k, []).append((int(x), int(y)))
                    bestk = max(bins, key=lambda k: len(bins[k]))
                    pts = bins[bestk]
                    cx = int(sum(p[0] for p in pts) / len(pts)) + rx1
                    cy = int(sum(p[1] for p in pts) / len(pts)) + ry1
                    add(cx, cy, min(1.0, len(pts) / 500.0), "color", c)
                    method = "color"
        except Exception:
            pass

    return {"ok": bool(candidates), "method": method, "candidates": candidates[:5],
            "resolution": {"width": w, "height": h}, "ms": int((time.time() - t0) * 1000)}


def detect_objects(req):
    t0 = time.time()
    query = (req.get("query") or "").lower().strip()
    min_score = float(req.get("min_score", 0.5))
    max_objects = max(1, min(int(req.get("max_objects", 20)), 50))
    region = req.get("region")
    img, w, h, (rx1, ry1, rx2, ry2), roi = capture(region)
    # Mirage expects path/bytes/image; save ROI for speed when region given
    path = "/tmp/kde_worker_mirage.png"
    from PIL import Image
    Image.fromarray(roi).save(path)
    m = get_mirage()
    r = m.describe(path, sections=["objects"], fields=["bbox", "score", "description", "position"], max_objects=max_objects)
    items = []
    for o in r.get("objects", []) or []:
        score = float(o.get("score", 0))
        name = str(o.get("name", ""))
        if score < min_score:
            continue
        if query and query not in name.lower():
            continue
        bbox = o.get("bbox") or [0, 0, 0, 0]
        x1, y1, x2, y2 = [int(v) for v in bbox[:4]]
        # bbox is 0-1000 relative to described image (ROI)
        rh, rw = roi.shape[:2]
        px1, py1, px2, py2 = int(x1 * rw / 1000), int(y1 * rh / 1000), int(x2 * rw / 1000), int(y2 * rh / 1000)
        ax1, ay1, ax2, ay2 = rx1 + px1, ry1 + py1, rx1 + px2, ry1 + py2
        items.append({
            "name": name, "score": score, "description": o.get("description"),
            "x1": ax1, "y1": ay1, "x2": ax2, "y2": ay2,
            "cx": (ax1 + ax2) // 2, "cy": (ay1 + ay2) // 2,
        })
    items.sort(key=lambda c: (-c["score"], -((c["x2"] - c["x1"]) * (c["y2"] - c["y1"]))))
    return {"ok": bool(items), "count": len(items), "query": req.get("query"), "items": items,
            "resolution": {"width": w, "height": h}, "ms": int((time.time() - t0) * 1000)}


def main():
    # signal ready
    sys.stdout.write(json.dumps({"ok": True, "ready": True}) + "\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req.get("cmd")
            if cmd == "ping":
                resp = {"ok": True, "pong": True}
            elif cmd == "detect_text":
                resp = detect_text(req)
            elif cmd == "detect_objects":
                resp = detect_objects(req)
            elif cmd == "fast_action":
                resp = fast_action(req)
            elif cmd == "quit":
                resp = {"ok": True, "quit": True}
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
                break
            else:
                resp = {"ok": False, "error": f"unknown cmd: {cmd}"}
        except Exception as e:
            resp = {"ok": False, "error": str(e), "trace": traceback.format_exc()[-1500:]}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
