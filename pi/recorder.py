"""
Kiosk recorder service.

Runs as a systemd unit on a Raspberry Pi. Captures from a USB mic, segments
speech using webrtcvad, encodes each segment to Opus, queues it on local
disk (SQLite-backed) and uploads to the ingest server. Survives network
outages by retrying with exponential backoff.

No OpenAI key is ever stored on the Pi.
"""

from __future__ import annotations

import collections
import logging
import os
import queue
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import sounddevice as sd
import webrtcvad

CONFIG_PATH = os.environ.get("KIOSK_CONFIG", "/etc/kiosk-recorder/config.toml")
FRAME_MS = 30                # webrtcvad accepts 10/20/30 ms frames
PADDING_MS = 300             # pre-roll kept before first detected speech frame

log = logging.getLogger("kiosk-recorder")


# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
@dataclass
class Config:
    device_uid: str
    api_token: str
    server_url: str
    upload_path: str
    input_device: str
    sample_rate_hz: int
    channels: int
    vad_aggressiveness: int
    silence_end_ms: int
    min_segment_ms: int
    max_segment_ms: int
    spool_dir: Path
    min_free_mb: int

    @classmethod
    def load(cls, path: str) -> "Config":
        with open(path, "rb") as f:
            data = tomllib.load(f)
        uid = data["device"].get("device_uid") or _read_cpu_serial()
        return cls(
            device_uid=uid,
            api_token=data["device"]["api_token"],
            server_url=data["server"]["url"].rstrip("/"),
            upload_path=data["server"]["upload_path"],
            input_device=data["audio"]["input_device"],
            sample_rate_hz=int(data["audio"]["sample_rate_hz"]),
            channels=int(data["audio"]["channels"]),
            vad_aggressiveness=int(data["vad"]["aggressiveness"]),
            silence_end_ms=int(data["vad"]["silence_end_ms"]),
            min_segment_ms=int(data["vad"]["min_segment_ms"]),
            max_segment_ms=int(data["vad"]["max_segment_ms"]),
            spool_dir=Path(data["storage"]["spool_dir"]),
            min_free_mb=int(data["storage"]["min_free_mb"]),
        )


def _read_cpu_serial() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.lower().startswith("serial"):
                    return line.split(":")[1].strip()
    except OSError:
        pass
    return "unknown"


# ----------------------------------------------------------------------------
# Upload queue (SQLite-backed, survives reboots)
# ----------------------------------------------------------------------------
class UploadQueue:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                id              TEXT PRIMARY KEY,
                file_path       TEXT NOT NULL,
                started_at      TEXT NOT NULL,
                duration_ms     INTEGER NOT NULL,
                sample_rate_hz  INTEGER NOT NULL,
                attempts        INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL    NOT NULL DEFAULT 0
            )
            """
        )
        self.lock = threading.Lock()

    def enqueue(self, file_path: Path, started_at: datetime,
                duration_ms: int, sample_rate_hz: int) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO uploads (id, file_path, started_at, duration_ms, "
                "sample_rate_hz) VALUES (?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), str(file_path),
                 started_at.isoformat(), duration_ms, sample_rate_hz),
            )

    def next_ready(self) -> dict | None:
        now = time.time()
        with self.lock:
            row = self.db.execute(
                "SELECT id, file_path, started_at, duration_ms, sample_rate_hz, attempts "
                "FROM uploads WHERE next_attempt_at <= ? "
                "ORDER BY started_at LIMIT 1",
                (now,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "file_path": row[1],
            "started_at": row[2],
            "duration_ms": row[3],
            "sample_rate_hz": row[4],
            "attempts": row[5],
        }

    def mark_done(self, upload_id: str, file_path: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
        try:
            os.remove(file_path)
        except OSError:
            pass

    def mark_failed(self, upload_id: str, attempts: int) -> None:
        # Exponential backoff capped at 60 s.
        delay = min(60.0, 2 ** min(attempts, 6))
        with self.lock:
            self.db.execute(
                "UPDATE uploads SET attempts = attempts + 1, next_attempt_at = ? "
                "WHERE id = ?",
                (time.time() + delay, upload_id),
            )


# ----------------------------------------------------------------------------
# Audio capture + VAD segmentation
# ----------------------------------------------------------------------------
class Segmenter:
    """
    Pulls 30 ms PCM frames off a queue, runs them through webrtcvad, and yields
    finished speech segments as raw 16-bit mono PCM at the configured sample rate.
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.vad = webrtcvad.Vad(cfg.vad_aggressiveness)
        self.frame_bytes = int(cfg.sample_rate_hz * FRAME_MS / 1000) * 2  # 16-bit
        self.silence_frames_end = cfg.silence_end_ms // FRAME_MS
        self.padding_frames = PADDING_MS // FRAME_MS
        self.max_frames = cfg.max_segment_ms // FRAME_MS
        self.min_frames = cfg.min_segment_ms // FRAME_MS

    def stream(self, frame_q: "queue.Queue[bytes]"):
        ring: collections.deque[tuple[bytes, bool]] = collections.deque(maxlen=self.padding_frames)
        triggered = False
        voiced: list[bytes] = []
        silent_run = 0

        while True:
            frame = frame_q.get()
            if frame is None:
                return
            is_speech = self.vad.is_speech(frame, self.cfg.sample_rate_hz)

            if not triggered:
                ring.append((frame, is_speech))
                if sum(1 for _, s in ring if s) > 0.7 * ring.maxlen:
                    triggered = True
                    voiced.extend(f for f, _ in ring)
                    ring.clear()
                    silent_run = 0
            else:
                voiced.append(frame)
                silent_run = 0 if is_speech else silent_run + 1

                if silent_run >= self.silence_frames_end or len(voiced) >= self.max_frames:
                    if len(voiced) >= self.min_frames:
                        yield b"".join(voiced)
                    triggered = False
                    voiced = []
                    ring.clear()
                    silent_run = 0


def capture_loop(cfg: Config, frame_q: "queue.Queue[bytes]", stop: threading.Event) -> None:
    """Open the mic and push 30 ms frames into the queue. Retries on failure."""
    blocksize = int(cfg.sample_rate_hz * FRAME_MS / 1000)
    while not stop.is_set():
        try:
            with sd.RawInputStream(
                samplerate=cfg.sample_rate_hz,
                blocksize=blocksize,
                device=cfg.input_device,
                channels=cfg.channels,
                dtype="int16",
            ) as stream:
                log.info("microphone open: %s", cfg.input_device)
                while not stop.is_set():
                    data, _ = stream.read(blocksize)
                    frame_q.put(bytes(data))
        except Exception as exc:
            log.error("mic error, retrying in 10s: %s", exc)
            time.sleep(10)


# ----------------------------------------------------------------------------
# Opus encoding via ffmpeg pipe (avoids an opus-specific Python dependency)
# ----------------------------------------------------------------------------
def encode_opus(pcm: bytes, sample_rate_hz: int, out_path: Path) -> None:
    """Encode 16-bit mono PCM at sample_rate_hz to Opus 24 kbps."""
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(sample_rate_hz), "-ac", "1",
            "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", "24k", "-application", "voip",
            "-y", str(out_path),
        ],
        input=pcm,
        check=True,
    )
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg encode failed")


# ----------------------------------------------------------------------------
# Uploader thread
# ----------------------------------------------------------------------------
def upload_loop(cfg: Config, q: UploadQueue, stop: threading.Event) -> None:
    url = cfg.server_url + cfg.upload_path
    headers = {"Authorization": f"Bearer {cfg.api_token}"}
    client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))

    while not stop.is_set():
        item = q.next_ready()
        if not item:
            time.sleep(1.0)
            continue
        try:
            with open(item["file_path"], "rb") as f:
                files = {"file": (Path(item["file_path"]).name, f, "audio/ogg")}
                data = {
                    "device_uid":     cfg.device_uid,
                    "started_at":     item["started_at"],
                    "duration_ms":    str(item["duration_ms"]),
                    "sample_rate_hz": str(item["sample_rate_hz"]),
                }
                r = client.post(url, headers=headers, data=data, files=files)
            if r.status_code == 200:
                log.info("uploaded %s (%d ms)", item["id"], item["duration_ms"])
                q.mark_done(item["id"], item["file_path"])
            else:
                log.warning("server %s: %s", r.status_code, r.text[:200])
                q.mark_failed(item["id"], item["attempts"])
        except Exception as exc:
            log.warning("upload error: %s", exc)
            q.mark_failed(item["id"], item["attempts"])


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    cfg = Config.load(CONFIG_PATH)
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)

    q = UploadQueue(cfg.spool_dir / "queue.sqlite")
    frame_q: queue.Queue[bytes] = queue.Queue(maxsize=200)
    stop = threading.Event()

    def shutdown(*_):
        log.info("shutdown requested")
        stop.set()
        frame_q.put(None)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    threading.Thread(target=capture_loop,  args=(cfg, frame_q, stop), daemon=True).start()
    threading.Thread(target=upload_loop,   args=(cfg, q, stop),       daemon=True).start()

    seg = Segmenter(cfg)
    bytes_per_ms = cfg.sample_rate_hz * 2 / 1000.0  # 16-bit mono

    log.info("recorder started, device_uid=%s", cfg.device_uid)
    for pcm in seg.stream(frame_q):
        # Disk space guard
        free_mb = shutil.disk_usage(cfg.spool_dir).free // (1024 * 1024)
        if free_mb < cfg.min_free_mb:
            log.error("disk low (%d MB free) — dropping segment", free_mb)
            continue

        duration_ms = int(len(pcm) / bytes_per_ms)
        started_at  = datetime.now(timezone.utc)
        fname       = f"{cfg.device_uid}_{started_at.strftime('%Y%m%dT%H%M%S%fZ')}.opus"
        out_path    = cfg.spool_dir / fname
        try:
            encode_opus(pcm, cfg.sample_rate_hz, out_path)
        except Exception as exc:
            log.error("encode failed: %s", exc)
            continue
        q.enqueue(out_path, started_at, duration_ms, cfg.sample_rate_hz)
        log.info("segment queued: %s (%d ms)", fname, duration_ms)

    return 0


if __name__ == "__main__":
    sys.exit(main())
