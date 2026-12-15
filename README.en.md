# CutFlow · Automated Video Editing Agent

[中文](README.md)

CutFlow is an early-stage prototype for finding and reviewing short clips from Chinese spoken videos. Its planned workflow covers upload, transcription, candidate selection, subtitle editing, preview and export. The current implementation provides local development tools and an experimental H5 interface. It is not yet a complete editing service.

## Current capabilities

- Select candidate clips from a supplied timestamped transcript using a topic and an optional required phrase.
- Review candidate text and surrounding sentences in the H5 interface, and seek within a video selected locally in the browser.
- Select a candidate or choose sentences manually, adjust boundaries, caption text and layout, then validate the proposed edit through the local API.
- Probe media, extract speech audio, and render a single clip using FFmpeg. A faster-whisper adapter is available for locally supplied model weights.

Video upload, authentication, persistent projects and revisions, automatic transcription integration, and browser preview and export are still under development. The API has no authentication and must only be used locally with test data. Speech recognition with real model weights and complete audio/video synchronization have not yet been validated.

An optional SQLite revision API can be enabled by setting `CUTFLOW_LOCAL_DB` to a local database path before starting the API. The H5 interface can create a local project, save revisions and restore the latest version by project ID when captions match transcript sentences. New projects retain the topic and target duration. This development prototype has no user isolation or retention controls and stores transcripts in plaintext.

An SQLite task-lease prototype and a local analysis worker are included for development. The local API can enqueue analysis jobs, and the worker can poll continuously using `--watch`. This does not implement the planned production PostgreSQL queue. Cancellation prevents result publication and is checked between stages and transcription segments. It does not immediately stop a running FFmpeg or model call.

Setting `CUTFLOW_UPLOAD_DIR` enables an unauthenticated local chunk-upload prototype. The H5 page can calculate a file hash and resume interrupted uploads after the same file is selected again. It is not tus-compatible and does not yet associate uploads with projects or clean up completed files. Use it only for local testing.

## Run locally

Requirements include Python 3, Node.js, FFmpeg and ffprobe. FFmpeg must include libx264 and libass for rendering. On Windows, from the project root run:

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r apps/api/requirements.txt
.venv/Scripts/python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
```

In a second terminal, start the H5 development server:

```powershell
cd apps/h5
npm install
npm run dev
```

Open the local address printed by Vite. API documentation is available at `http://127.0.0.1:8000/docs`. The video selected in the H5 page stays in the browser. Make sure its transcript corresponds to that video.

Run tests and the frontend build from the project root:

```powershell
.venv/Scripts/python -m unittest discover -s tests -v
cd apps/h5
npm run build
```

The optional transcription adapter requires the dependencies in `workers/media/requirements-asr.txt` and a separately obtained local model directory. Its input audio must already be aligned to the source timeline. Refer to the Chinese README for the current media prototype details.

`workers/media/analyze.py` connects media probing, audio extraction, local transcription and candidate selection in a synchronous command. Its integration test uses synthetic media and a stub transcript. Real model inference and background task integration remain unverified.

## Project layout

| Path | Purpose |
| --- | --- |
| `apps/h5` | Vue H5 review prototype |
| `apps/api` | Local FastAPI prototype |
| `packages/planner` | Candidate selection and edit validation |
| `workers/media` | Media probing, transcription adapter and rendering |
| `tests` | Unit and media regression tests |
| `docs` | Product, architecture and delivery plans, currently in Chinese |

The planning documents and three review records are indexed in [docs/README.md](docs/README.md).
