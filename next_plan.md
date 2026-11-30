# Next Plan - KDE MCP Desktop Engine

## Goal
Make the KDE MCP engine more deterministic, observable, and safe to replay, while keeping the fast path first: `workflow replay -> deterministic tools/template/OCR/ROI -> bounded model fallback`.

## Tomorrow (Priority Order)

### 1) Run audit log (foundation)
- [ ] Add `.kilo/runs/` JSONL logging for every tool/action.
- [ ] Record: timestamp, command, tool, args (redacted), result status, duration_ms, coords/target, confidence, verify result, screenshot path, error.
- [ ] Add `desktop_run_log(limit=50)` MCP tool for quick inspection.
- **Done when:** each `desktop_do`/`desktop_sequence`/`desktop_fast_action` writes a run record.

### 2) Stronger verification
- [ ] Extend workflow `verify` types: `active_window_contains`, `ocr_contains`, `template_match`, `file_exists`, `clipboard_contains`.
- [ ] Add per-step verify option in workflow steps.
- [ ] Fail closed on verify mismatch; no silent workflow overwrite.
- **Done when:** a workflow can verify a specific ROI/template/text before and after critical steps.

### 3) Human takeover / safety gate
- [ ] Add `needs_human` result state for low confidence, unknown dialog, CAPTCHA/2FA, or repeated verify failure.
- [ ] Add `desktop_resume(confirm=true|false)` or explicit confirmation flow; do not auto-click uncertain targets.
- [ ] Default thresholds: object detect candidate >=0.5, auto-click >=0.8 with clear top margin; Needle/action confidence >=0.8.
- **Done when:** uncertain actions stop safely with reason and screenshot/evidence.

### 4) Workflow engine v2
- [ ] Add workflow metadata: `version`, `aliases`, `params`, `secret_refs`, `success_count`, `last_run`, `last_status`.
- [ ] Add retries/timeouts per step; deterministic tie-break and stable command matching.
- [ ] Only auto-promote workflow when all required verifies pass.
- **Done when:** `desktop_do` can run parameterized verified workflows and records outcome stats.

### 5) Deterministic form fill
- [ ] Add `desktop_form_fill(form, dry_run=true, stop_on_error=true)`.
- [ ] Field schema: `name,type,value,locator,verify,required,secret_ref`.
- [ ] Locator priority: selector/id/name (browser CDP/Playwright when allowed) > label text+ROI > template > relative coords.
- [ ] Per-field loop: focus -> locate -> clear -> input -> verify. Redact secret values in logs.
- **Done when:** a sample form can be filled with dry-run plan and verified per-field results.

## Later (This Week)

### 6) Better grounding
- [ ] Evaluate AT-SPI2 for native KDE app accessibility tree.
- [ ] Add browser CDP/Playwright path for web DOM selectors (only where allowed/supported).
- [ ] Keep OpenCV/OCR/ROI as fallback; no bot-detection evasion.

### 7) Live observability UI
- [ ] Upgrade `kde-live.mjs`: run timeline, before/after screenshots, cursor trail, verify badges, workflow record/replay controls.
- [ ] Add endpoint to read `.kilo/runs/` recent entries.

### 8) File/workspace tools
- [ ] Add scoped `desktop_upload`, `desktop_download`, `desktop_list_files`, `desktop_read_file_text`.
- [ ] Restrict paths to allowed workspace/container dirs; log file operations.

## Optional Bounded Fallbacks
- [ ] **Mirage (vision fallback only):** `strategy="mirage"` / `desktop_detect_objects`; persistent worker, writable `HF_HOME=/config/.cache`, `min_score>=0.5`, auto-click only high-confidence clear winner, verify before click.
- [ ] **Needle (NL parser only):** strict schema, no free shell, `dry_run`, confidence gate; emits deterministic tool plan executed by existing tools.

## Non-Goals
- No LLM-per-screenshot default loop.
- No bot-detection/CAPTCHA bypass.
- No silent auto-click on ambiguous/low-confidence targets.
- No heavy Bytebot-style full-stack rewrite unless multi-user task queue/UI becomes required.

## Validation Checklist
- [ ] Re-run known workflows: `search dog in google`, `search rocket in google`.
- [ ] Add one form-fill dry-run and one verified execution.
- [ ] Confirm logs redact secrets and include verify evidence.
- [ ] Confirm replay failure falls back safely and does not overwrite verified workflow.