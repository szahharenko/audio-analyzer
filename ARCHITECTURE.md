# Kiosk Audio Analyzer — Architecture

## Goal

Capture dialogs at multiple physical kiosks, transcribe them, and store everything in one central database for later analysis. Mixed languages (Estonian / Russian / English). 2–10 locations.

## High-level flow

```
+--------------------+        +------------------+        +-------------------+
|  Raspberry Pi 4B   |        |  Ingest server   |        |   PostgreSQL 16   |
|  + USB microphone  |  HTTPS |  (FastAPI)       |        |                   |
|                    | -----> |                  | -----> | locations         |
|  recorder.py       | upload |  /ingest/audio   |        | devices           |
|  (VAD segments     |  opus  |       |          |        | recordings        |
|   60–120 s)        |        |       v          |        | transcripts       |
|  systemd auto-run  |        |  worker (arq)    |        |                   |
+--------------------+        |  -> OpenAI API   | <----- |                   |
                              |  gpt-4o-transcr. |        |                   |
                              +------------------+        +-------------------+
                                       |
                                       v
                              S3-compatible object storage
                              (raw .opus files, kept as
                               source of truth)
```

## Why this shape

**Pi only records and uploads.** It never holds the OpenAI key. If a kiosk SD card is stolen, no secrets leak.

**Audio is the source of truth, not the transcript.** All chunks are kept in object storage. If a better transcription model exists in 6 months, you re-run the worker over the bucket — no data loss.

**VAD-segmented chunks (60–120 s).** Continuous recording would cost ~$260/kiosk/month at OpenAI rates. Voice-activity detection drops the bill ~5–10× because kiosks are silent most of the time.

**One central Postgres, not per-kiosk SQLite.** With 2–10 locations the analytics value comes from comparing across locations, which is painful with file-per-Pi storage.

**Pi has a local SQLite upload queue.** If WiFi drops, recordings accumulate on disk and replay when the link comes back. Nothing is lost on network outage.

## Component summary

| Component | Choice | Reason |
|---|---|---|
| OS on Pi | Raspberry Pi OS Lite 64-bit (Bookworm) | Smallest reliable base, official support |
| Capture | `sounddevice` (PortAudio) | Stable Python binding, works with USB mics |
| VAD | `webrtcvad` aggressive=2 | Battle-tested, low CPU |
| Codec | Opus 24 kbps mono 16 kHz | ~5× smaller than WAV, fine for speech |
| Upload queue | SQLite + httpx with exponential backoff | Survives outages, no extra daemon |
| Auto-start | systemd unit, `Restart=always` | Survives crashes and power cycles |
| Transport | HTTPS multipart POST with bearer token | Simple, standard, easy to debug |
| Ingest API | FastAPI + uvicorn behind Caddy | Auto-TLS, async, minimal ops |
| Job queue | arq (Redis-backed) | Lighter than Celery, async-native |
| Transcription | OpenAI `gpt-4o-transcribe` | Best multilingual quality incl. Estonian; auto language detection |
| Object storage | S3-compatible (Hetzner / Backblaze B2 / MinIO) | Cheap, durable, easy to re-process |
| Database | PostgreSQL 16 | Standard, full-text search via `tsvector` for transcript search |
| Reverse proxy | Caddy | One-line HTTPS |

## Cost estimate (10 kiosks, ~4 h of real speech/day each)

- OpenAI transcription: ~$0.006/min × 240 min × 10 = **$14.40/day ≈ $430/month**
- Hetzner CPX21 server: **€5/month**
- Hetzner Object Storage 100 GB: **€5/month**
- Total infra ≈ **€440/month** at 10 locations. Linear in kiosks and in speech minutes.

## GDPR notes (you are in Estonia, this is EU)

You must:
1. Post visible signage at each kiosk: "Audio recording in progress" with controller details.
2. Pick a lawful basis — usually legitimate interest (Art. 6(1)(f)) for a kiosk; document it.
3. Set a retention period (e.g. 30 days for raw audio, 12 months for transcripts) and run a delete job.
4. Provide a way to honour erasure requests (delete by `recording_id` cascades to transcript).
5. If kiosks are inside a workplace, employees are data subjects too — separate consent flow.

Schema includes `retention_until` on `recordings` so the delete job is one cron line.

## Failure modes and what catches them

| Failure | What catches it |
|---|---|
| Pi loses WiFi | Local SQLite queue keeps files; uploads resume |
| Pi power-cuts mid-recording | systemd restarts service; partial opus chunk is discarded on next boot |
| Mic unplugged | Service logs error, retries device open every 10 s |
| Ingest server down | Pi backs off (1s → 2s → 4s … capped 60s); local disk holds ~2 weeks at 24 kbps |
| OpenAI API error | arq retries with backoff; recording row stays `status=pending_transcription` and is picked up later |
| Disk full on Pi | Recorder refuses new chunks once <500 MB free; alarms via systemd notify |
| SD card corruption (long-term) | Mitigate by using A2 industrial SD or boot from USB SSD; recommended for kiosks running 24/7 |

## What is in this folder

- `ARCHITECTURE.md` — this file
- `README.md` — step-by-step deployment
- `pi/recorder.py` — capture + VAD + upload queue
- `pi/config.example.toml` — per-kiosk config
- `pi/kiosk-recorder.service` — systemd unit
- `pi/install.sh` — first-boot provisioning script
- `server/app.py` — FastAPI ingest
- `server/worker.py` — arq transcription worker
- `server/requirements.txt`
- `server/schema.sql` — Postgres schema
- `server/docker-compose.yml` — server stack (Postgres + Redis + app + worker + Caddy)
