# Next Plan - KDE MCP Desktop Engine

## Goal
Stabilize Mirage MCP object detection as a bounded fallback in the deterministic KDE MCP flow.

## Focus now
- [ ] **Mirage end-to-end MCP smoke:** confirm `desktop_detect_objects` works cleanly through MCP/vision worker in `debian-kde` (resolved `/opt/kde-venv/bin/python`, warm worker, cache in `/config/.cache`).
- [ ] **Worker/runtime diagnostics:** if smoke fails, capture worker startup/import error, stderr, timeout cause, and container dep/path mismatch; fix without adding heavy stack.
- [ ] **Detection quality/safety:** keep `min_score>=0.5` default for auto action; return bbox/score/label; verify-before-click; no auto-click on ambiguous/low-confidence targets.
- [ ] **Performance:** prefer ROI/region, in-container capture+detect, warm persistent worker; avoid image round-trips.

## Later
- [ ] Needle `desktop_nl` bounded parser (strict schema, dry-run, no free shell).
- [ ] Run audit log / stronger verification / human gate / workflow v2 / form fill / observability / file tools (see git history; deferred).