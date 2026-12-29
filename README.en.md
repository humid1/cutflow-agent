# CutFlow · Automated Video Editing Agent

[中文](README.md)

For blocked local cleanup, the [recovery runbook](docs/cleanup-recovery-runbook.md) (Chinese) describes how to inspect unconfirmed executions and provide the confirmation token through standard input instead of command arguments.

A project-scoped, read-only diagnostic can identify known cleanup consistency conflicts. It neither confirms process termination nor repairs or deletes data automatically.

After stopping writers, administrators can also locate malformed jobs and unconfirmed orphan executions. Such anomalies conservatively pause cleanup and can affect other accounts' cleanup progress. Stop older API and worker processes before upgrading; see the recovery runbook.

CutFlow helps creators find a continuous clip in a Chinese spoken video, review its transcript, edit captions and framing, and export a vertical video after previewing it. This is a **local development prototype**, not a production service. The [planning index](docs/README.md) links to the product documents and three review rounds (in Chinese).

## What works today

When a recovered export uses an older render profile and its file remains accessible, the page labels it as historical and allows playback or download. An older preview cannot confirm an export under the current profile. Project recovery shows current associated jobs, not a complete historical export list. The scope of upgrade and caption checks is documented in [the render delivery review](docs/audits/10-render-delivery.md) (Chinese).

- See file size and available duration after selecting a video, with an immediate 1 GiB size check. Resume an interrupted upload by selecting the same file again.
- Enter a timestamped transcript, or configure a local faster-whisper model and submit a background transcription job. Transcription passes the required phrase and topic as `hotwords` hints (falling back once to plain decoding on decoder failure or pathological repetition). Find candidates by topic, target duration and an optional required phrase, or select a continuous range manually. Conspicuous repetition in an automatic transcript triggers a listening warning without rewriting the source text; manual edits are not checked again automatically.
- Candidate searches report progress and result counts. Choosing a candidate or a manual range moves focus to the editor; cancelling a replacement preserves the current edits. Up to three candidates can be added to a comparison panel showing range, duration, required-phrase preview match and source sentences, with single-candidate playback or sequential queue playback through the single source player.
- When a required phrase is absent, show up to three source sentences with a one-character difference as listening clues. A manual range is checked before saving, then validated again against the stored transcript on the server; caption edits and similar clues cannot satisfy the required phrase.
- When the complete topic is absent, candidates may use partial literal topic clues from the transcript, showing the matched clues and a listening warning. Source sentences are labeled for exact topic matches, topic clues and the required phrase. This is not semantic understanding and needs review.
- Update a saved project's topic, target duration and required phrase while reusing its source and transcript. Unsubmitted changes prompt before closing the editor or leaving, and the transcript stays read-only until those changes are submitted or discarded. Browsers may not warn on crashes or forced termination. Once confirmed, pages holding the old intent cannot save, request a preview or export.
- Change sentence boundaries, caption text, framing, caption style presets (`standard`, `bold`, `minimal`) and literal keyword highlights (up to 20 words, 1–20 characters each) and see the clip duration immediately. Style and highlights are saved in the revision document, restored with history and loaded with the project (older documents without style fields fall back to `standard` with no highlights); external SRT output stays plain text. In revision history you can compare any two loaded versions side by side — clip range, duration, framing, caption style, keyword highlights and per-sentence caption changes (caption times shown relative to the clip start, matching SRT) — or pick "当前草稿（未保存）" (unsaved draft) on either side to compare current editor input against a saved version with an explicit list of unsaved caption edits and out-of-range edits that won't be saved, and download either revision's SRT directly without changing the current edit. Restoring still asks for confirmation and explicitly mentions unsaved caption/selection or intent changes that will be replaced. Saving warns when edited captions fall outside the selected range. Rendering wraps captions using estimated character widths (highlights use an inline warm-gold colour tag while ASS control sequences in user text stay escaped) and may shrink long captions; inspect the preview, and regenerate previews created under an older renderer before confirming an export. Restore an earlier revision for the same intent as a new revision, render a 540×960 preview, confirm the revision, duration and expiry, and export a 1080×1920, 30 fps MP4 to play or download, or download external SRT subtitles for the current saved revision (same source as burned captions, including overrides).
- Browse local project history, or restore a project or analysis task according to the most recent explicit action; `?project=<project-id>` / `?analysis=<job-id>` query parameters or `/p/<project-id>` / `/analysis/<job-id>` path aliases also open a specific record. Use a candidate's timestamp to seek, or play it with one surrounding sentence on each side. Replacing media, opening a project or loading an analysis result warns about edits and requests with unknown outcomes. Unsaved input is not restored on reload. Recovered analysis results and results arriving over existing edits require explicit loading, with confirmation when current content exists; a blank, unchanged page may load results automatically.
- View processing stages, elapsed time, attempt history and stage timelines, cancel tasks, and retry failed or cancelled analysis, preview and export jobs. Export retries require preview confirmation again. Stages can be restored after a reload, and late results from cancelled jobs cannot be published.
- Retry an uncertain submission in the current page. Preview and export requests reuse valid jobs for the same revision, and a replacement waits for the prior render to confirm it has stopped. Project creation, save, restore and intent-update outcomes can be checked after reload. The page first persists and reads back the account-scoped recovery clue before submitting one of these project changes; other request keys are not retained across reloads.
- When a page is restored from the browser back-forward cache (bfcache), it covers the workspace and verifies the current session account and opened project before showing it again. If both are unchanged, unsaved caption and intent edits are kept; a failed check offers retry without treating network errors as deletion, while a deleted project or changed account triggers the existing clearing or reload flow.
- Before confirming a full-resolution export, the page shows a full hard-subtitle preview table of the current saved revision (row number, clip-relative timing/duration, character count, full text, and warnings for long captions or short reading duration estimated with the renderer's width rule). Unsaved local edits are never included in the preview or export.
- Confirm a local project cleanup in two steps and view its pending or residual-review status. An observed unconfirmed task exit is shown as a waiting notice. This does not establish that all copies have been erased.
- New projects become inaccessible and enter cleanup seven days after creation; the list shows their expiry. Projects created before this upgrade are not automatically enrolled.

Inputs must be MP4/MOV with one H.264 video track and one AAC audio track, 1–20 minutes long, at most 1 GiB and no larger than 1920×1080 in either orientation. Flagged HDR is unsupported. Only process media you have permission to use. When an upload is rejected for codec (e.g. HEVC/H.265), HDR, dimensions or size, the `422` response includes a local FFmpeg conversion command (POSIX shell and PowerShell forms plus an argument array, using only `input.mp4`/`cutflow-input.mp4` placeholders so server paths are never exposed), and the H5 shows a switchable, copyable command box to run on your own computer before re-uploading. The server never transcodes rejected uploads automatically, and returns no command for duration or stream-count violations.

## Run locally

You need Python 3, Node.js, FFmpeg and ffprobe. Rendering requires an FFmpeg build with libx264 and libass. The examples below use Windows PowerShell from the repository root. Data is stored in the current user's local directory, outside the repository.

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r apps/api/requirements.txt
$work = Join-Path $env:LOCALAPPDATA 'CutFlowDev'
New-Item -ItemType Directory -Force -Path $work | Out-Null
# Initialize the artifact directory only for a new instance; verify the original path during recovery.
New-Item -ItemType Directory -Force -Path (Join-Path $work 'artifacts') | Out-Null
$env:CUTFLOW_LOCAL_DB = Join-Path $work 'projects.sqlite'
$env:CUTFLOW_JOBS_DB = Join-Path $work 'jobs.sqlite'
$env:CUTFLOW_UPLOAD_DIR = Join-Path $work 'uploads'
$env:CUTFLOW_ARTIFACT_DIR = Join-Path $work 'artifacts'
# Optional: enable invitation sessions and owner-filtered resources; omit for unauthenticated local mode
$env:CUTFLOW_AUTH_DB = Join-Path $work 'auth.sqlite'
# Run only for a brand-new instance; bind existing data using the migration guidance below.
$created = .venv/Scripts/python workers/media/instance_admin.py create --projects $env:CUTFLOW_LOCAL_DB --jobs $env:CUTFLOW_JOBS_DB --uploads $env:CUTFLOW_UPLOAD_DIR --artifacts $env:CUTFLOW_ARTIFACT_DIR --auth $env:CUTFLOW_AUTH_DB --confirm | ConvertFrom-Json
if (-not $created.instanceId) { throw 'Instance creation failed; inspect the output' }
$env:CUTFLOW_INSTANCE_ID = $created.instanceId
# Record this ID in trusted configuration outside the data directories for subsequent starts.
.venv/Scripts/python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
```

For an existing instance, stop the API and all workers, back up the databases and directories, and independently establish that the selected paths belong together. Replace `create` with `bind`, record the returned ID outside the data directories, then use `check --expected-id <recorded-id>`. Omit `--auth` when authentication is disabled. Missing, unbound or inconsistent components block startup; binding never silently replaces an existing marker. See the [instance identity and recovery runbook](docs/instance-identity-runbook.md) for interruptions, backups and limitations.

Use `workers/media/backup_admin.py` (`create`, `verify`, `restore`, `verify-restored`) for offline local backups. Independently stop all writers and descendants, and keep the backup ID and manifest digest outside the backup. Restore to a new directory, verify its resulting manifest, and configure `CUTFLOW_RECOVERY_ID` before starting services. See the [backup and recovery guide](docs/consistent-backup-restore.md) for commands, pending jobs, credentials and limitations.

Backup and recovery verification reject jobs whose identifiable, existing project or upload belongs to a different owner. They cannot establish ownership when a target has been deleted or its reference is unrecognizable. Older backups with conflicts may now be refused; consult the recovery guide for investigation.

After stopping writers, `backup_admin.py diagnose-job-ownership` provides a paginated, read-only report of conflicting or unverifiable job references. It omits account IDs and transcripts but includes job and target IDs. See the recovery guide for commands and limitations.

Newly committed upload prefixes have segment integrity evidence checked during backup and recovery. Prefixes already present before migration remain unverified, with counts and bytes reported by the commands. The page retains temporary files for investigation if upload integrity fails, but normal session expiry cleanup still applies. Stop older API and worker processes before upgrading; mixed-version writers are unsupported.

After stopping writers, `backup_admin.py diagnose-upload-integrity` can locate source-instance upload faults without changing data. Resuming a missing committed file no longer creates an empty replacement. See the recovery guide for scope and privacy limits.

For a recovery directory still locked pending verification, `diagnose-restored-job-ownership` uses independently recorded recovery receipt values to inspect job references without unlocking it. Keep writers stopped and protect the identifiers in its report.

For an older backup refused due to job ownership conflicts, `diagnose-backup-job-ownership` uses independently recorded backup anchors to inspect references without modifying or restoring the archive.

Restored authenticated instances require the matching restored authentication database; the API refuses to start if it is omitted. Older recovery batches lack this policy, so consult the guide for safe compatibility and migration.

After a renderer upgrade, retrying an already submitted task request with the same key and confirmation returns its original successor without creating another export. Retry a failed old successor to use the current renderer; a new export still requires confirmation of a current preview. See the [job retry notes](docs/job-retry-implementation.md) (Chinese) for compatibility limits.

H5 API fetches bind the workspace's expected account. If the session changes elsewhere, the API rejects a mismatched request before executing it and the page reloads. Browser-initiated media and download requests still rely on authentication and ownership checks. Upgrade the API and H5 together, and ensure proxies preserve `X-Cutflow-Expected-Account` and `X-Cutflow-Session-Changed`; older clients and APIs do not provide this protection.

Project outcome checks store only request keys, operation types and necessary project IDs in account-scoped session storage for the current tab, never transcripts or request bodies. Unknown does not mean failed, and no operation is replayed automatically. Clearing browser storage or force-terminating the browser may still lose these clues. If recovery storage is unreadable, fails read-back verification, rejects a write, or already holds 50 clues, the page blocks project creation, save, restore and intent updates before submitting and keeps existing clues and edits. Upgrade the API and H5 together; see the [recovery plan](docs/project-request-recovery-plan.md) and [persistence safeguards](docs/h5-project-request-persistence-plan.md) (Chinese).

In a second terminal at the repository root, start the worker:

```powershell
$work = Join-Path $env:LOCALAPPDATA 'CutFlowDev'
$env:CUTFLOW_INSTANCE_ID = '<independently-recorded-instance-id>'
.venv/Scripts/python workers/media/local_worker.py (Join-Path $work 'jobs.sqlite') --watch --artifacts (Join-Path $work 'artifacts') --uploads (Join-Path $work 'uploads') --projects (Join-Path $work 'projects.sqlite')
```

In a third terminal, start the H5 application:

```powershell
cd apps/h5
npm install
npm run dev
```

Open the local address printed by Vite. The API reference is available at `http://127.0.0.1:8000/docs`. After uploading a video and entering a timestamped transcript, you can create a project, save an edit, render a preview and export it. Keep the worker running. Projects and transcripts are stored in SQLite; media is stored under the local directory above. With `--uploads` configured, the worker cleans incomplete uploads older than 24 hours at startup and every 15 minutes while running. It does not clean while stopped, and completed media is excluded. Locked files and invalid session identifiers are retained without blocking other expired sessions.

Discarding an incomplete upload first closes the session, then removes its temporary file. If the file is locked, the worker retries cleanup, or the user can retry the delete. Stop older API and worker processes before upgrading; mixed versions are unsupported. Older open records with missing files still require manual investigation; see the [recovery plan](docs/upload-discard-recovery-plan.md) (Chinese).

Upload recovery records are separated by account and matched against the server's expected file digest and size. If browser storage is unavailable, retry works within the current page, but may not survive a refresh. Upgrade API and H5 together: the page refuses to resume against older status responses without a digest. Legacy unscoped browser records are retained and may contain file digests and upload IDs; clearing site data also removes other unfinished-upload recovery records.

The current H5 opts into joining an in-progress upload of the same file for the same account, and reconciles offset conflicts with the server. Discarding a shared upload closes that session for the other tabs, which must restart. Uploading again after completion can create a new asset; older clients and separate instances do not participate in this coordination.

With `--artifacts`, new jobs keep analysis intermediates, render subtitles and outputs in that private directory. At startup and periodically while running, the worker removes identifiable stale task files while preserving files protected by an active lease and registered outputs. Unknown files, unmarked temporary directories from older versions, and ambiguous contents are left in place. Files in use are retried on a later sweep. This does not replace project deletion or full data-retention cleanup.

After confirming an unmarked legacy temporary directory is no longer in use, inspect it and remove it explicitly by name with the local operator tool; by default only non-link directories older than 24 hours with a known legacy layout are eligible:

```powershell
.venv/Scripts/python workers/media/artifact_admin.py (Join-Path $work 'artifacts') list
.venv/Scripts/python workers/media/artifact_admin.py (Join-Path $work 'artifacts') remove '.cutflow-render-old-name' --projects-db (Join-Path $work 'projects.sqlite') --confirm
```

After cleanup, verify known local residuals and compact SQLite databases once the API and workers have stopped writing. Verification covers only known records, identifiable files and `-wal`/`-shm`/`-journal` sidecar files; it does not prove backups or physical media were erased:

```powershell
.venv/Scripts/python workers/media/storage_admin.py verify-project (Join-Path $work 'projects.sqlite') 'project-id' --jobs-db (Join-Path $work 'jobs.sqlite') --uploads-db (Join-Path $work 'uploads/uploads.sqlite') --artifacts (Join-Path $work 'artifacts') --require-clear
.venv/Scripts/python workers/media/storage_admin.py compact (Join-Path $work 'projects.sqlite') (Join-Path $work 'jobs.sqlite') (Join-Path $work 'uploads/uploads.sqlite') --confirm
```

`verify-project` reports `knownDataCleared` as `false` when residuals are found, `null` when evidence is incomplete or ownership cannot be established, and `true` when all supported checks in the supplied scope are complete and clear. New cleanups retain the minimal project-to-upload association transactionally for 30 days; legacy, expired or invalid associations remain unknown. Inspect `unverifiedChecks` and shared-upload references; `--require-clear` exits zero only for `true`. Missing or mismatched instance markers prevent `true`. Stop writes and verify the supplied scope: markers cannot identify stale backups of the same instance, prevent tampering, or prove physical erasure.

Association records contain project and upload identifiers, which are sensitive local metadata; restrict access to the project database and backups. Running workers prune expired records; stopped workers cannot do so. Reads do not extend retention, and database journals and backups may retain old records. Account APIs do not return the association, and cleanup receipts remain `RESIDUAL_REVIEW`.

Use the read-only job report to summarize task kinds, states, stages, duration distributions and desensitized failure reasons without printing media, transcript text, captions or internal paths:

```powershell
.venv/Scripts/python workers/media/job_report.py (Join-Path $work 'jobs.sqlite') --since-hours 24
```

Use the read-only cleanup report to summarize pending deletions, cleaning/residual-review states, oldest wait time and known blockers:

```powershell
.venv/Scripts/python workers/media/cleanup_report.py (Join-Path $work 'projects.sqlite') --jobs-db (Join-Path $work 'jobs.sqlite')
```

The page and report can show a sanitized reason and timestamp from the last cleanup attempt. This is a possibly stale observation; its absence does not establish healthy cleanup. See the [local cleanup recovery runbook](docs/cleanup-recovery-runbook.md) for configuration, unconfirmed executions, ownership conflicts and blocked files.

With the same `--projects`, `--uploads` and `--artifacts` locations as the API, the worker processes internally pending-deletion projects: it waits for related executions to stop, removes identifiable job artifacts and database contents, and removes the original upload and related analyses when no active project references it. Unconfirmed exits, locked files or ambiguous ownership remain pending. Minimal creation-request key digests kept for replay protection are removed by the worker after 30 days. The deletion endpoint is available, but deletion receipts remain `RESIDUAL_REVIEW` (not proof of physical erasure) because legacy temporary files, database journals and backups have not all been verified.

Use the read-only project cost report to aggregate per-project task counts, active execution seconds (excluding queue wait, including failures and retries) and identified source/artifact byte sizes; shared source bytes are reported separately so they are not double-counted in totals, and no topic, transcript or path is printed:

```powershell
.venv/Scripts/python workers/media/project_cost_report.py (Join-Path $work 'projects.sqlite') --jobs-db (Join-Path $work 'jobs.sqlite') --uploads-dir (Join-Path $work 'uploads') --artifacts-dir (Join-Path $work 'artifacts')
```

If a pending deletion stays blocked by an unconfirmed execution after an abnormal exit, first verify that the task process and all descendant processes have stopped, then inspect and explicitly confirm that execution with the local operator tool. It does not inspect operating-system process state, refuses executions with an active lease, and never unlocks automatically; its output contains internal tokens, so do not share it or write it to logs:

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list-project (Join-Path $work 'projects.sqlite') 'project-id'
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') confirm-stopped 'job-id' 'execution-token' --projects-db (Join-Path $work 'projects.sqlite')
```

The seven-day period for new projects starts at creation. New requests are denied after expiry, and the worker advances cleanup at startup and on its periodic scan. No files are processed while the worker is stopped. Media transfers recheck access before subsequent blocks and abort when access is revoked, but already sent or buffered data cannot be recalled. Projects created before this upgrade are not automatically expired; the project list shows this and they can be submitted for cleanup manually.

### Optional: local account management

With authentication enabled, use the same database path as the API from the repository root. Only `init` creates or initializes a database; other commands require an existing file.

```powershell
$authDb = Join-Path $env:LOCALAPPDATA 'CutFlowDev/auth.sqlite'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb init
.venv/Scripts/python -m apps.api.auth_admin --db $authDb create-account
# Replace <account-id> with the identifier printed above
.venv/Scripts/python -m apps.api.auth_admin --db $authDb issue-invitation '<account-id>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb revoke-invitations '<account-id>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb deactivate-account '<account-id>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb purge-sessions
.venv/Scripts/python -m apps.api.auth_admin --db $authDb audit-events --limit 100
```

The issue command prints the invitation once to standard output. It expires after 24 hours by default; `--ttl` accepts 1 second to 7 days. Deliver it through a trusted channel and keep it out of logs, URLs and shared terminals. Issue a new invitation for the same account to sign in again. Revocation invalidates all unused invitations for that account without ending existing sessions; deactivation invalidates its sessions and prevents new invitations. A fixed login window shared by the authentication database temporarily blocks login after 10 invalid invitations for up to five minutes, and a per-source sub-limit blocks the same direct source after 3 failures (stored only as a digest); existing sessions are unaffected. Sources default to the direct peer; only when that peer is listed in `CUTFLOW_TRUSTED_PROXIES` (comma-separated IPs/CIDRs) is the trusted proxy's `X-Forwarded-For` used. See [infra/README.md](infra/README.md) for a reverse-proxy example. Use `audit-events` to inspect recent local authentication events; invitation and session tokens are excluded. `purge-sessions` deletes revoked or expired session records. Events remain in the authentication database without automatic expiry, so protect the database and backups. They do not identify operators or provide tamper resistance or centralized alerting. This tool is for trusted local use and does not provide self-service recovery.

### Optional: candidate reranking

Run an Ollama-compatible service with an installed model. Set the following in **both** the API and worker terminals before starting them:

```powershell
$env:CUTFLOW_RERANK_MODEL = 'installed-local-model-name'
$env:CUTFLOW_RERANK_PORT = '11434'
```

The page displays an unchecked consent option. Only when selected are candidate transcript excerpts and context sent to the service on `127.0.0.1`. Verify that the service and model do not forward data externally; rejecting explicit `:cloud` and `-cloud` model names does not prove the service is offline. The model can only reorder up to eight validated rule-generated windows, selected to limit temporal overlap; it is not called when fewer than two distinct windows are available. It cannot add cuts or relax the required phrase. Missing configuration, timeouts or invalid output trigger at most one retry and then rule-based fallback. Each attempt waits up to about eight seconds; cancellation may wait for the current attempt, and whether server inference stops depends on the service. Reranking weights are not distributed here; protocol tests use a mock service, and real-model quality and latency remain unverified.

### Optional: local speech recognition

```powershell
.venv/Scripts/python -m pip install -r workers/media/requirements-asr.txt
```

Obtain a faster-whisper/CTranslate2 model directory separately. In the API terminal, set `$env:CUTFLOW_MODEL_DIR = 'absolute path to model directory'` before starting the API. The worker and API must use the same Python environment and have access to the model directory. Model weights are not distributed with this repository; check their license. Manual transcripts work without a model. Recognition quality and timing require evaluation on the target hardware with authorized speech samples.

## Verification

```powershell
.venv/Scripts/python -m unittest discover -s tests -v
cd apps/h5
npm run build
```

Automated tests cover synthetic media, uploads, jobs and rendering. The transcription integration test uses a stub. A real model was also run once on synthetic Chinese speech and made recognition errors; see the [local verification record](docs/asr-local-verification.md) (Chinese). The repeated-transcript warning was also smoke-checked with a real model and public speech; see the [real-speech verification record](docs/real-speech-verification.md) (Chinese). Neither check establishes real-world accuracy. Synthetic checks of timing, rotation and variable frame rates are described in the [media verification record](docs/media-sync-verification.md) (Chinese). Mobile devices, other timestamp combinations, full caption presentation and real footage still need the [acceptance plan](docs/07-delivery.md).

See the [mobile layout review](docs/audits/07-mobile-review.md) (Chinese) for desktop simulations and their limits; these do not replace testing on phones.

Optionally run the two-account media smoke test with synthetic video, a manual transcript and real FFmpeg (no speech model required):

```powershell
.venv/Scripts/python tests/e2e/owned_media_smoke.py
```

It uses temporary storage to check upload, selection, preview, export, account isolation and cleanup of known files. `RESIDUAL_REVIEW` does not prove all copies have been removed.

If Playwright and Chromium are installed for the current Python environment, optionally run the H5 deep-link/status browser smoke check (it starts a temporary API on port 8000 and Vite on a free port, checking deep-link normalization, attempt/elapsed status, all three render-version mismatch messages, external SRT download, caption style/highlight validation and the FFmpeg guidance shown on HEVC rejection):

```powershell
python tests/e2e/h5_deep_link_smoke.py
```

With a supported test video and local model, optionally run the real-model end-to-end smoke test:

```powershell
.venv/Scripts/python tests/e2e/real_model_smoke.py --video 'test-video.mp4' --model 'model-directory' --topic 'phrase in recognized transcript'
```

It uploads, analyzes, selects, previews and exports using temporary storage, which is removed afterward. The topic must literally match the recognized transcript or there may be no candidate. Add `--analysis-only` to inspect analysis results for clips that intentionally have no candidates, or `--expect-no-speech` to verify a silent-clip failure. This check does not replace human quality assessment.

Use `tests/evaluation/cer.py` or `cer_batch.py` to calculate single-sample or aggregate character error rates locally. Prepare references consistently first: the tools do not convert between simplified and traditional Chinese. See the [evaluation guide](docs/asr-evaluation.md) for commands, failure handling and an example.

For acceptance items that depend on external resources, local offline evaluation, evidence-checking and prototype tools are also provided under `tests/evaluation/` (`blind_eval.py`, `candidate_eval.py`, `device_acceptance.py`, `anchor_bench.py`, `pause_trim.py`, `boundary_eval.py`, `latency_bench.py`, `human_metrics.py`): two-rater blind-review packing and adjudication scoring, mechanical-proxy candidate comparison, T01–T13 evidence bundle and SHA-256 verification, flash/tone/subtitle timing-anchor and T11 rotation/VFR/audio-video-offset checks, preloaded-model no-reuse 20-run latency benchmarks, sentence-boundary absolute-error median/P95, 5-person paired time-savings and 8-stage timeline summaries, and an offline semi-automatic pause-trim prototype. **Passing automated tests or synthetic-load runs for these tools does not mean real-device acceptance, the 20-sample authorized-speech blind review, or listening review has been completed.** Commands, file formats and scope limits are documented in [docs/evaluation-toolkit.md](docs/evaluation-toolkit.md) (Chinese).

## Current limitations

Without `CUTFLOW_AUTH_DB` the API has no sign-in, account isolation or access control. Setting it enables invitation sessions, CSRF and same-origin checks and per-account resource filtering. Invitations are issued and revoked through local operator commands; self-service recovery, account-level and distributed rate limiting, tamper-evident audit logging and cross-database atomic transactions are still missing. Source-level fixed-window rate limiting, trusted-proxy client resolution (`CUTFLOW_TRUSTED_PROXIES`) and an HTTPS reverse-proxy example in `infra/` exist, but still require verification in a real deployment. Bind to localhost and use trusted test data only; do not expose it to the internet. Transcripts and media are stored locally in plaintext. Project deletion endpoints and 7-day expiry cleanup (plus 24-hour upload session expiry) immediately revoke access and remove known job data and identifiable files, but deletion receipts stay in `RESIDUAL_REVIEW` because SQLite free pages/journals, backups and physical media residuals are not proven erased. Uploads use an internal resumable protocol, not tus, and tasks use single-host SQLite rather than a production queue. Cancellation prevents stale result publication; analysis, rendering and verification subprocesses stop after the worker observes cancellation or a lost lease. Analysis jobs without `--artifacts` and older versions can leave system temporary files after forced termination; automatic cleanup only runs while the worker is running. Transcription passes the required phrase and topic as `hotwords` to faster-whisper (never combined with `initial_prompt`), falling back once to plain decoding only on decoder failure or pathological repetition; this does not guarantee correct proper nouns. Candidate selection uses literal transcript rules rather than semantic understanding. Similarity clues cover normalized alphanumeric phrases of 2–24 characters and scan at most 50,000 characters; they may be irrelevant or incomplete. Long captions need manual review. Internal subtitle timing uses 10 ms precision; captions shorter than 10 ms after clipping are rejected. External SRT files reflect saved caption overrides of the selected revision, not unsaved edits. The current render profile is `portrait-v3` (adding caption style presets and keyword highlights over `portrait-v2`): `portrait-v2` previews/exports are marked `renderVersionCompatible=false`, confirming an export against one returns `409 PREVIEW_VERSION_MISMATCH`, and retrying old jobs or requesting new previews automatically uses `portrait-v3`. Older saved documents without `style`/`highlightWords` render as `standard` with no highlights. With the default `standard` style and no highlights, ASS and rendered pixels match `portrait-v2` (verified by comparing real FFmpeg frames), but cross-version artifacts are still never reused. Highlights match literal strings only (simplified/traditional variants or synonyms must be listed explicitly). Conversion guidance assumes FFmpeg is installed on the user's machine; the HDR→SDR filter chain (`zscale` + `tonemap=hable`) requires an FFmpeg build with zscale and tonemap (tested end-to-end on this development machine with outputs passing `inspect_metadata`, not on every build or extreme HDR footage).

| Path | Purpose |
| --- | --- |
| `apps/h5` | Vue mobile-browser workspace |
| `apps/api` | Local FastAPI, upload, project and task storage |
| `packages/planner` | Rule-based candidate selection and edit validation |
| `workers/media` | Media probing, transcription, rendering and worker |
| `tests` | Unit, media and API regression tests (plus offline tools in `tests/evaluation/`) |
| `docs` | Research, plans, acceptance criteria and three review rounds |
