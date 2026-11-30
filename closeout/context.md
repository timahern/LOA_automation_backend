# closeout — Context

## What this is
Close-out tracker (Phase 1: backend only, **read-only**). For a project, reads
the company's **Close Out Documentation** generic tool in Procore and reports,
per item (one item per sub/scope): which close-out documents are required,
which are marked received, what files are attached, and flags for items that
look wrong (e.g. closed while documents are still missing). No UI yet, no
writes to Procore, no file downloads.

## Auth — the house pattern, nothing new
Same as Sub-Chaser: the signed-in user's Procore OAuth tokens via
`sub_chaser.procore_fetch.procoreGet` (session tokens, 401 → refresh → retry,
429 backoff). NEVER the SSM/service tokens.

## Procore facts (verified 2026-11-24 on Joe&The Juice Wythe, 3112630)
All IDs live in `config.py` — nowhere else.
- Tool `305682` "Close Out Documentation", defined company-wide.
  `GET /rest/v1.0/companies/71927/generic_tools` works;
  `/projects/{id}/generic_tools` is a 404.
- Items: `GET /rest/v1.0/projects/{pid}/generic_tools/305682/generic_tool_items`.
  The **list** rows already carry `custom_fields` + `assignees` (identical to
  the per-item show call), so status = one paged call per project.
- Custom fields on an item (`custom_fields["custom_field_<id>"]`):
  - `294896` Required Close Out Documents — `lov_entries`, `[{id, label}]`
  - `295620` Required Documents Received — `lov_entries`, `[{id, label}]`
  - `294897` Sub Contractor Closeout Attachments — `prostore_files`, `[{id, label, url}]`
- **Match documents by label, never option id** — each field has its own ids
  (Warranty = 255374 in Required, 256225 in Received). Order is arbitrary.
- Option lists: `GET /rest/v1.0/custom_field_definitions/{def_id}/custom_field_lov_entries?company_id=71927`
  (the `/companies/{id}/...` form is a 404). Required has 9 options; Received
  has 8 — **no "Attic Stock"**, so a required Attic Stock can never be marked
  received. It's in `IGNORED_DOC_TYPES`, so it's skipped entirely. (Any OTHER
  required label the Received field can't hold is still reported `unknown`
  with a warning.)
- The older field set ("Close OutDocumentation Default", 432557) has **no
  Received field** — but as of 2026-11-24 it's assigned to NO project: all 7
  checked use 434671 (`GET /rest/v1.0/projects/{pid}/configurable_field_sets`
  lists the project's active set per tool). And Procore puts all three field
  keys on EVERY item, even 2022/2024 ones — so the "Received key absent ->
  unknown" rule in status.py never fires on real data. If a project ever uses
  432557, detect it from that endpoint, not from the item.
- `IGNORED_DOC_TYPES` (config.py, currently "Attic Stock") are dropped
  everywhere: columns, statuses, required/received lists, flags, warnings,
  filename guesses.
- File URLs are signed `storage.procore.com` links (`sig=`) that redirect to a
  60-second S3 URL. Never store or return them; re-fetch the item to download.
- `/generic_tool_item_responses` works (200) but was empty on every item;
  `/responses` and `/attachments` are 404s. Not used in Phase 1.

## Files
- `config.py` — tool id, field ids, default company, fallback doc-type labels
- `procore_fetch.py` — `get_closeout_items()`, `get_doc_type_labels()`
  (falls back to config labels if the LOV endpoint fails)
- `doc_types.py` — `guess_doc_type(filename, labels)` keyword matcher
- `status.py` — pure `build_row()` / `build_status()`; `get_closeout_status()`
  is the only function that fetches
- `routes/closeout.py` — `POST /closeout/status` `{project_id, company_id?}`
- `test_closeout.py` + `fixtures/3112630_items.json` — offline tests
  (`python -m unittest closeout.test_closeout -v`). The fixture is the real
  item list, sanitized: URLs, sig params, logins/emails and descriptions removed.
- Spike: `scripts/closeout_spike.py <project_id>` dumps raw JSON to
  `spike_output/` (gitignored — raw project data).

## Row rules
Per document type (union of both option lists + any label seen on items):
`received` (required & ticked) · `likely_received` (required, not ticked, but
an attached file's guessed_type matches — a filename guess, needs a human) ·
`missing` (required, not ticked, no matching file) ·
`received_not_required` · `not_required` · `unknown` (required, but no
Received field on the item, or the Received field can't hold that label).

Flags: `closed_incomplete` (closed + any true `missing`; `likely_received` and
`unknown` don't count) · `unconfirmed` (only gaps are `likely_received`) ·
`received_unknown` · `files_without_received` · `received_without_files`.
Each row also has `unclassified_files` — files with no confident guess
(no match, or several matches), for a human to open.
`last_updated` = item `updated_at` — APM edits bump it too, so it is NOT
"last sub activity". Assignees are id/name/company only (no logins).

## One file ≠ one document (design rule)
Subs send combined PDFs (`Report_016555.pdf` covers FLW + Warranty on three
items). So the file flags are count-based only, and `guess_doc_type()` returns
None for a filename that points at zero OR several types.
`matching_doc_types()` already returns every match — that's the hook for
letting one file cover several documents later. Not built yet on purpose.

## Phase 2 (UI) — routes the page uses
- `GET /closeout/projects` — all projects, active AND inactive
  (`/rest/v1.0/projects?filters[by_status]=All`, one call, has project_number).
- `POST /closeout/status` `{"mock": true}` — the fixture through the real
  build_status; only when the server env has `CLOSEOUT_MOCK_ENABLED=1` (never
  the Host header — spoofable). Set in the local .env only.
- `GET /closeout/file/<pid>/<item_id>/<file_id>` — re-fetches the item with the
  user's session tokens, 302s to the fresh signed URL (empty body, no-store,
  no-referrer). Exempt from the x-api-key check in server.py because it's a
  plain link opened in a new tab; Procore's own permissions are the gate.
- Each row has `procore_url` from `config.PROCORE_ITEM_URL` (verified, needs company_id).
- Frontend: `LOA_Automation_FrontEnd/.../src/pages/CloseoutPage.jsx` (+ .css),
  route `/closeout`, nav "Close-Out Tracker". Reuses SubChaserPage.css (sc2-*).

## Phase 3 — preview + labels + the ONE Procore write
- **Write rules (proven on Sandbox 878603, closed Close Out-9):**
  `PATCH .../generic_tool_items/{id}` with
  `{"generic_tool_item": {"custom_field_295620": [Received LOV ids]}}`. It
  REPLACES the whole list, so `procore_write.update_received()` re-reads the
  item immediately before every write and sends current ids + new ones, minus
  ONLY the labels explicitly passed in `remove` (the UI's "Also uncheck in
  Procore" opt-in, default off). Nothing else is ever dropped (asserted before
  the PATCH, verified after). `add_received()` = the add-only wrapper.
  Closed items accept it and stay closed;
  `updated_at` moves. Response = the full updated item. Open items accept it
  too, and the write sends NO email to distribution members — both verified
  on Sandbox Close Out-11.
- `closeout/labels.py` -> `closeout/labels.db` (sqlite, WAL, created on first
  use, gitignored via `*.db` / `*.db-*`).
  **Fallback:** any sqlite/OS error opening, reading or writing it raises
  `labels.LabelsUnavailable`. Status (real, mock, and the row returned after a
  save) then uses no labels (filename guesses only), appends
  `status.LABELS_UNAVAILABLE_WARNING` to `warnings` and sets
  `labels_available: false` (true otherwise). `POST /closeout/label` returns
  503 for dry run and confirm — the label is saved BEFORE the Procore write,
  so a dead DB means nothing reaches Procore. On EC2 the service user must be
  able to write `closeout/` (sqlite also creates -wal/-shm files beside it). Table `file_labels`: file_id PK,
  project_id, item_id, filename, doc_types (JSON list; [] = "none of these"),
  labeled_by (Procore /me name), labeled_at.
- In build_status a saved label beats the filename guess; files carry
  `doc_types` (effective list) + `labeled`; a labeled file is never unclassified.
- `GET /closeout/file/.../content` — streams the bytes (PDF/png/jpg/gif/webp
  only, by extension AND storage content-type; else 415). Needs x-api-key (the
  page fetches it into a blob). No bearer token is sent to storage/S3.
- `POST /closeout/label` — `dry_run: true` = no writes, returns will_add /
  will_remove / already_received / not_receivable / remove_not_ticked /
  remove_conflicts; `confirm: true` = save label, then update_received; a
  failed Procore write keeps the label, `procore.ok=false`. Returns the rebuilt
  row. Neither/both flags = 400. `remove_received` overlapping `doc_types` = 400.
  remove_conflicts = other files STILL ATTACHED to the item whose saved label
  has a doc being unchecked; confirming with conflicts needs
  `acknowledge_conflicts: true`, else 409 and nothing is written.
- UI: `src/components/CloseoutPreviewModal.jsx` — viewer, ←/→ across the
  files of the rows on screen, checkboxes from label/guess, "Also uncheck in
  Procore" under any doc that's ticked but un-labeled (warns if another file is
  labeled with it), "Save label + mark received" -> dry run -> confirm step
  with separate "Will be checked" / "Will be unchecked" lists (+ a required
  "uncheck anyway" box on conflicts). Disabled on mock data (real project).
- End-to-end (2026-11-24, Sandbox Close Out-10, real route + real Procore,
  stand-in files since Sandbox has no attachments): add + explicit remove,
  other options kept, conflict -> 409, un-tag without opt-in = no change,
  restored. Log: spike_output/878603_write/e2e_remove.json.

## Download close-out package (built 2026-11-30, local only)
Read-only toward Procore. `closeout/package.py` (pure plan/index/summary +
`build_package`) and `closeout/download_jobs.py` (background jobs).
- **Why a job:** EC2 runs `gunicorn --workers 1 --timeout 2000` (sync) behind
  nginx `proxy_read_timeout 720` on the HTTPS block. A long request would freeze
  the whole app and could time out, so: `POST /closeout/download` -> 202
  {job_id}; `GET /closeout/download/<job>` polls {state, done, failed, total};
  `GET /closeout/download/<job>/zip` streams the zip and deletes its folder in
  the generator's `finally` (send_file + call_on_close does NOT fire: passthrough).
  The /zip path is exempt from x-api-key (plain link) — the 128-bit job id is the
  capability. Max 2 concurrent builds (429). Jobs are in memory only.
- `POST /closeout/download/summary` = `package.summarize(status)`: totals
  {files, labeled, guessed, unclassified, missing} + per-sub breakdown.
- Temp: system temp dir, `closeout_zip_*`. `sweep_stale()` deletes those older
  than 1h (not running jobs) at blueprint import (startup) and on every new job.
  A failed job deletes its folder immediately.
- **Layouts** (`package.LAYOUTS`; every entry: `zip_paths` list + `paths_by_doc`).
  Name order for every layout: saved label -> confident guess -> original filename.
  - `by_doc_type` = **DEFAULT** (`package.DEFAULT_LAYOUT`). One folder per doc
    type; folder + file-name words live in `config.PACKAGE_DOC_TYPES` (a missing
    label falls back to itself). Files: `<Sub> <words>` ("Mikoma DGC Lien
    Waiver.pdf"); sub = title before " - "; trade added ONLY when that sub has
    several items ("Jersey Tile (Ceramic Tile) Warranty.pdf"; no trade -> item
    number). A combined file is downloaded once and written into EACH of its
    types' folders, named for that folder. Unclassified: `_Unsorted/<Sub> -
    <original>`; labeled "none of these": `_Other/` (same naming).
  - `by_sub` (kept, API-only via `"layout": "by_sub"`, not in the UI):
    `<item title>/<Sub - Doc type>.pdf`, combined labels "Warranty + DGC FLW"
    (`SHORT_DOC_NAMES`), unclassified in `<item title>/_Unsorted/`.
  - Clashes " (2)" case-insensitively per folder; `sanitize()` for Windows.
- Each file: re-read the item for a fresh signed URL right before downloading
  (one GET per file), one retry with a new link on a storage error. A failed
  file is skipped, logged, listed in the index as "couldn't download"; only a
  PermissionError (signed out) stops the job. ZIP_STORED, 4 parallel downloads,
  parts streamed to disk then written into the zip under a lock.
- `Closeout Index.csv` (UTF-8 BOM, formula-safe cells): one row per item per
  required doc, plus rows for unclassified files, failed downloads, and files
  that cover no required doc. Extra column "Original file name".
- Real runs 2026-11-30, Wythe 3112630: 14 files, 0 failed, 20 MB (by_sub 14 s;
  by_doc_type 4 s, all 14 files labeled by then).
- Tests: `python -m unittest closeout.test_package -v` (70).

## Next (not started)
Per-document file matching beyond labels; reading responses once some project
actually uses them.
