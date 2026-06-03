"""
arq worker that transcribes recordings via OpenAI's API and writes the
result to Postgres. Run with:  arq worker.WorkerSettings
"""

from __future__ import annotations

import io
import json
import logging
import os
from uuid import UUID

import asyncpg
import boto3
from arq.connections import RedisSettings
from openai import AsyncOpenAI

DB_URL        = os.environ["DATABASE_URL"]
REDIS_URL     = os.environ.get("REDIS_URL", "redis://redis:6379")
S3_ENDPOINT   = os.environ["S3_ENDPOINT"]
S3_BUCKET     = os.environ["S3_BUCKET"]
S3_ACCESS_KEY = os.environ["S3_ACCESS_KEY"]
S3_SECRET_KEY = os.environ["S3_SECRET_KEY"]
MODEL         = os.environ.get("TRANSCRIBE_MODEL", "gpt-4o-transcribe")

log = logging.getLogger("worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

_openai = AsyncOpenAI()  # uses OPENAI_API_KEY env var
_s3 = boto3.client(
    "s3",
    endpoint_url=S3_ENDPOINT,
    aws_access_key_id=S3_ACCESS_KEY,
    aws_secret_access_key=S3_SECRET_KEY,
)


async def startup(ctx: dict) -> None:
    ctx["db"] = await asyncpg.create_pool(DB_URL, min_size=1, max_size=5)


async def shutdown(ctx: dict) -> None:
    await ctx["db"].close()


async def transcribe(ctx: dict, recording_id: str) -> None:
    db: asyncpg.Pool = ctx["db"]
    rec_uuid = UUID(recording_id)

    row = await db.fetchrow(
        "SELECT id, object_key, status FROM recordings WHERE id = $1",
        rec_uuid,
    )
    if not row:
        log.error("no recording %s", recording_id)
        return
    if row["status"] == "transcribed":
        return

    await db.execute("UPDATE recordings SET status='transcribing' WHERE id=$1", rec_uuid)

    # Download from object storage
    obj = _s3.get_object(Bucket=S3_BUCKET, Key=row["object_key"])
    audio_bytes = obj["Body"].read()

    try:
        # Multilingual: no language hint, let the model auto-detect.
        # verbose_json gives us per-segment timestamps when supported.
        result = await _openai.audio.transcriptions.create(
            model=MODEL,
            file=(row["object_key"].split("/")[-1], io.BytesIO(audio_bytes), "audio/ogg"),
            response_format="json",
        )
    except Exception as exc:
        log.exception("transcription failed for %s", recording_id)
        await db.execute(
            "UPDATE recordings SET status='failed', error=$2 WHERE id=$1",
            rec_uuid, str(exc)[:500],
        )
        raise   # arq will retry

    text     = getattr(result, "text", "") or ""
    language = getattr(result, "language", None)
    segments = getattr(result, "segments", None)

    async with db.acquire() as conn, conn.transaction():
        await conn.execute(
            """
            INSERT INTO transcripts (recording_id, model, language, text, segments)
            VALUES ($1, $2, $3, $4, $5)
            """,
            rec_uuid, MODEL, language, text,
            json.dumps(segments) if segments else None,
        )
        await conn.execute(
            "UPDATE recordings SET status='transcribed', error=NULL WHERE id=$1",
            rec_uuid,
        )
    log.info("transcribed %s (%d chars, lang=%s)", recording_id, len(text), language)


class WorkerSettings:
    functions    = [transcribe]
    on_startup   = startup
    on_shutdown  = shutdown
    redis_settings = RedisSettings.from_dsn(REDIS_URL)
    max_tries    = 5
    job_timeout  = 300
