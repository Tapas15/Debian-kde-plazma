# Sandbar-style KDE desktop control for Kilo

This project controls the already-running `debian-kde` desktop (`http://localhost:5000`, X11 `:1`).

## What was added

- `kde_control.py` - local CLI bridge (`screenshot/click/type/key/exec`) via `docker exec`.
- `kde_mcp_server.py` - MCP server exposing desktop tools for Kilo/agent clients.
- `debian/control-api.py` - Sandbar-style HTTP control API to run inside the container.
- `debian/s6-services/control-api/run` - s6 service script for the control API.

## Fast path (works now, no container rebuild)

Use docker-exec control through MCP:

```powershell
# from this folder
python kde_mcp_server.py
```

MCP tools: `desktop_info`, `desktop_screenshot`, `desktop_observe`, `desktop_mouse_position`, `desktop_move`, `desktop_click`, `desktop_drag`, `desktop_scroll`, `desktop_type`, `desktop_key`, `desktop_active_window`, `desktop_windows`, `desktop_focus_window`, `desktop_launch`, `desktop_wait`, `desktop_clipboard_get`, `desktop_clipboard_set`, `desktop_detect_text`, `desktop_detect_objects`, `desktop_fast_action`, `desktop_decide`, `desktop_bash`, `desktop_sequence`, `desktop_workflow_list`, `desktop_workflow_run`, `desktop_workflow_delete`, `desktop_do`.

Quick detection/action: `desktop_fast_action` does fast deterministic capture+decision+action. Strategies: `template`/`color`/`text` (RapidOCR) and `object`/`mirage` (Cactus Mirage object detection). `desktop_detect_text` uses persistent RapidOCR worker. `desktop_detect_objects` uses persistent Mirage worker and returns objects with `score >= min_score`. Use OCR for UI text; use Mirage only as fallback for semantic visual targets (dog/car/etc), with verify-before-click.

## Speed improvements (implemented)

- **Persistent vision worker** (`kde_vision_worker.py`): runs inside `debian-kde` via resolved container Python (`KDE_CONTAINER_PYTHON`, default `/opt/kde-venv/bin/python`), keeps RapidOCR and Mirage loaded. `desktop_detect_text`, `desktop_detect_objects`, and `desktop_fast_action` use it through `_vision_worker_call`.
- **ROI-first**: pass `region=[x1,y1,x2,y2]` to `desktop_detect_text`/`desktop_detect_objects`/`desktop_fast_action` to scan only a small area.
- **Hot path**: capture+detect happens in-container; only target JSON returns. Use template/color/known coords for fastest deterministic clicks; OCR worker for text; Mirage worker only for semantic/ambiguous visual targets.
- **Cache**: worker sets `HF_HOME=/config/.cache/huggingface`, `XDG_CACHE_HOME=/config/.cache`.

Measured on live desktop: first worker call includes model init; repeated calls avoid reloading. Full-screen inference is still content-dependent (seconds); ROI and deterministic-first routing reduce latency.

Workflows are saved in `.kilo/workflows/*.json`. They are deterministic step lists (tool + args) and only auto-run when `verified=true`.

- `desktop_sequence(command, steps, record_on_success=true, verify=...)` - executes steps; on success+verification, records verified workflow.
- `desktop_do(command)` - if a verified workflow matches, executes it immediately (no model planning). Returns `source: "workflow"`.
- `desktop_workflow_list/run/delete` - manage saved workflows.

Verification types: `active_window_contains` (`text`) and `ocr_contains` (`text`). Record only after successful verification; on replay failure, fall back to normal deterministic tools and do not silently overwrite workflow.

## Live interactive execution flow (BrowserOS-style)

```powershell
node kde-live.mjs
# open http://127.0.0.1:8765
```

The UI runs an observe-act loop against the live KDE desktop: periodic screenshots + state (`desktop_observe`), click/move on image, type/key actions. Use this to watch and interactively control execution; use Kilo MCP tools for agent-driven automation.

## Live mouse cursor in KDE web desktop (localhost:5000)

Selkies serves the KDE desktop on `http://localhost:5000`. To make the remote X11 mouse pointer visible in that web view, enable Selkies cursor passthrough and restart Selkies:

```bash
docker exec debian-kde bash -lc "printf 'true' > /run/s6/container_environment/SELKIES_ENABLE_CURSORS; printf 'true' > /run/s6/container_environment/SELKIES_USE_BROWSER_CURSORS; s6-svc -t /run/service/svc-selkies"
```

Then refresh `http://localhost:5000`. These `/run/s6/container_environment` values are runtime-only; for persistence across container recreation, set `SELKIES_ENABLE_CURSORS=true` and `SELKIES_USE_BROWSER_CURSORS=true` in container env/Dockerfile. If you see a duplicated cursor, disable `SELKIES_USE_BROWSER_CURSORS` and keep `SELKIES_ENABLE_CURSORS`.

## Kilo MCP config

Add to project `.kilo/kilo.json` (or global Kilo config):

```json
{
  "$schema": "https://app.kilo.ai/config.json",
  "mcp": {
    "kde-desktop": {
      "type": "local",
      "command": ["python", "C:/Users/Tapas/Documents/projects/Dubai_competetion_projects/experiment/computer_for_agent/debian_making/kde_mcp_server.py"],
      "environment": {
        "KDE_CONTAINER": "debian-kde",
        "KDE_DISPLAY": ":1"
      },
      "enabled": true
    }
  }
}
```

Restart/reload Kilo after config change. Then ask Kilo to use `kde-desktop` tools.

## Optional: Sandbar-style in-container control API

Copy files into running container and start it:

```powershell
docker cp debian/control-api.py debian-kde:/usr/local/bin/control-api.py
docker exec debian-kde chmod +x /usr/local/bin/control-api.py
docker exec -e SANDBAR_TOKEN=change-me -e DISPLAY=:1 -d debian-kde python3 /usr/local/bin/control-api.py
```

Then set MCP env:

```json
"environment": {
  "KDE_CONTROL_URL": "http://localhost:8080",
  "KDE_CONTROL_TOKEN": "change-me"
}
```

(If you want host access, also publish port 8080 when creating container.)

## Security

Control API has no auth fallback when token is unset; set `SANDBAR_TOKEN`/`KDE_CONTROL_TOKEN`. Docker-exec MCP path has host Docker access - treat as trusted local tooling.
