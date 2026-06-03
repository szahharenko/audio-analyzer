"""
Ingest API.

  POST /ingest/audio
    Headers: Authorization: Bearer <device api token>
    Form:
      device_uid     : str
      started_at     : RFC3339 timestamp
      duration_ms    : int
      sample_rate_hz : int
      file           : binary (opus)

The Pi never holds the OpenAI key. The server stores the file in
S3-compatible object storage, writes a recordings row, and enqueues a
transcription job that the worker picks up.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import boto3
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, Form, Header, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse

# ----------------------------------------------------------------------------
# Settings (read from env, kept simple)
# ----------------------------------------------------------------------------
DB_URL          = os.environ["DATABASE_URL"]
REDIS_URL       = os.environ.get("REDIS_URL", "redis://redis:6379")
S3_ENDPOINT     = os.environ["S3_ENDPOINT"]
S3_BUCKET       = os.environ["S3_BUCKET"]
S3_ACCESS_KEY   = os.environ["S3_ACCESS_KEY"]
S3_SECRET_KEY   = os.environ["S3_SECRET_KEY"]
RETENTION_DAYS  = int(os.environ.get("AUDIO_RETENTION_DAYS", "30"))
MAX_UPLOAD_MB   = int(os.environ.get("MAX_UPLOAD_MB", "20"))

app = FastAPI(title="Kiosk Audio Ingest")
_db: asyncpg.Pool | None = None
_arq = None
_s3 = boto3.client(
    "s3",
    endpoint_url=S3_ENDPOINT,
    aws_access_key_id=S3_ACCESS_KEY,
    aws_secret_access_key=S3_SECRET_KEY,
)


@app.on_event("startup")
async def _startup() -> None:
    global _db, _arq
    _db = await asyncpg.create_pool(DB_URL, min_size=1, max_size=10)
    _arq = await create_pool(RedisSettings.from_dsn(REDIS_URL))


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _db:
        await _db.close()


# ----------------------------------------------------------------------------
# Auth: bearer token -> device row
# ----------------------------------------------------------------------------
def _hash_token(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


async def authed_device(authorization: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(401, "empty token")
    row = await _db.fetchrow(
        "SELECT id, device_uid, location_id FROM devices WHERE api_token_hash = $1",
        _hash_token(token),
    )
    if not row:
        raise HTTPException(401, "unknown token")
    await _db.execute("UPDATE devices SET last_seen_at = now() WHERE id = $1", row["id"])
    return dict(row)


# ----------------------------------------------------------------------------
# Health
# ----------------------------------------------------------------------------
@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True}


# ----------------------------------------------------------------------------
# Ingest endpoint
# ----------------------------------------------------------------------------
@app.post("/ingest/audio")
async def ingest_audio(
    device:         dict       = Depends(authed_device),
    device_uid:     str        = Form(...),
    started_at:     str        = Form(...),
    duration_ms:    int        = Form(...),
    sample_rate_hz: int        = Form(...),
    file:           UploadFile = File(...),
):
    if device_uid != device["device_uid"]:
        raise HTTPException(403, "device_uid mismatch")

    body = await file.read()
    if len(body) == 0:
        raise HTTPException(400, "empty body")
    if len(body) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, "too large")

    try:
        started_dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "bad started_at")

    rec_id = uuid.uuid4()
    key = (
        f"recordings/{started_dt:%Y/%m/%d}/"
        f"{device['device_uid']}/{rec_id}.opus"
    )

    _s3.put_object(Bucket=S3_BUCKET, Key=key, Body=body, ContentType="audio/ogg")

    retention_until = started_dt + timedelta(days=RETENTION_DAYS)
    await _db.execute(
        """
        INSERT INTO recordings
          (id, device_id, location_id, started_at, duration_ms, sample_rate_hz,
           codec, bytes, object_key, status, retention_until)
        VALUES ($1,$2,$3,$4,$5,$6,'opus',$7,$8,'uploaded',$9)
        """,
        rec_id, device["id"], device["location_id"],
        started_dt, duration_ms, sample_rate_hz,
        len(body), key, retention_until,
    )

    await _arq.enqueue_job("transcribe", str(rec_id))
    return JSONResponse({"recording_id": str(rec_id), "status": "queued"})
