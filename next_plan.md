# Next Plan - KDE MCP Desktop Engine

## Goal
Stabilize Mirage MCP object detection as a bounded fallback in the deterministic KDE MCP flow.

## Focus now
- [x] **Mirage end-to-end MCP smoke:** `desktop_detect_objects` passes through MCP/vision worker in `debian-kde` (resolved container python, warm worker, `/config/.cache`); ROI smoke passed.
- [~] **Worker/runtime diagnostics:** timeout/stderr capture, `kill+communicate()` cleanup, `desktop_vision_health` added; still missing persistent failure diagnostics artifact/log.
- [x] **Detection quality/safety:** `min_score` default/param, bbox/score/label returned; `desktop_fast_action` now returns `needs_human` for ambiguous/low-confidence click targets and verifies cursor after action.
- [~] **Performance:** warm persistent worker, in-container capture+detect, ROI supported/tested; missing default ROI-first in higher flows, downscale/max-dim, faster Mirage config.

## Later
- [ ] Needle `desktop_nl` bounded parser (strict schema, dry-run, no free shell).
- [~] Run audit log / stronger verification / human gate / workflow v2 / form fill / observability / file tools (see git history; deferred).

## Sandbar/Bytebot borrow (faster + deterministic)

### Sandbar
- [x] **Fixed X11 input primitive**: `kde_xinput` (libxdo+XTEST, `XSync`, key/button validation, focus guard arg) built/rebuilt in container; core input tools use it with xdotool fallback.
- [x] **Hard per-action deadlines**: core MCP tools + workflow tools wrapped via `_tool` with timeout capture, typed error codes (`timeout/invalid_input/internal_error`), and docker/worker timeouts.
- [x] **Strict fail-closed validation**: coords/region/button/key/scroll/strategy/threshold/score/limits validated; workflow command/steps/tool allowlist verified; invalid calls return typed errors.
- [~] **Pinned reproducible runtime**: Dockerfile updated for `/opt/kde-venv` deps/cache env; running container not rebuilt.

### Bytebot
- [x] **Idempotent app launch/focus**: `desktop_launch` checks window_name, focuses existing window, returns `already_running`; re-test passed.
- [x] **Typed action schema/dispatcher**: core and workflow tools normalized via `_tool`; workflow results include ok/status and tool allowlist checks.
- [ ] **Scoped file ops**: read/write/list under allowed roots only; realpath normalize; temp-write then move; explicit success/error.
- [x] **Action correlation/audit record**: `.kilo/runs/actions-YYYYMMDD.jsonl` via `_audit/_tool`; `desktop_run_log` added; workflow tools now audited.






## Sandbar - best for faster execution + deterministic

| Borrow | Why | How in your setup |
|---|---|---|
| **Fixed X11 input primitive (libxdo + XTEST, same Display, XSync, focus/XID guard)** | Deterministic clicks/keys; prevents focus-race misfires; no shell parsing | Add small C/helper or tight xdotool path that verifies active owned window before XTEST; keep fixed argv/allowlist. |
| **Hard per-action/request deadlines** | Bounds hangs; predictable failure (`timeout`) instead of stuck worker | Enforce timeout on every MCP tool/worker call; kill+`communicate()` cleanup; return typed timeout. |
| **Strict fail-closed validation** | Deterministic behavior; unknown/bad input never executes loosely | Validate tool args, coords, key/button enums, regions, paths; reject unknown fields/modes with explicit error codes. |
| **Pinned build-time deps/runtime image** | Fast startup, reproducible env; no runtime install drift | Bake `/opt/kde-venv` vision deps in Dockerfile; pin versions; no `pip install` at run time. |

## Bytebot - best for faster execution + deterministic

| Borrow | Why | How in your setup |
|---|---|---|
| **Idempotent app launch/focus** | Avoids duplicate windows, focus drift, wasted retries | Before launch, check `wmctrl`/`desktop_windows`; if present activate/maximize, else launch; verify active window. |
| **Typed action schema + single dispatcher** | Deterministic routing; no ambiguous action handling | Keep fixed action enum (`move/click/drag/type/key/scroll/detect_*`), validated params, one execution path per action. |
| **Scoped file ops with normalized paths** | Deterministic artifact I/O; avoids path surprises | `desktop_read/write/list` only under allowed roots; resolve realpath; temp-write then move; explicit success/error. |
| **Action correlation/audit record** | Reproducible debugging; confirms what actually happened | Log JSONL per action: input, resolved target, coords/confidence, verify, screenshot path, duration, status. |