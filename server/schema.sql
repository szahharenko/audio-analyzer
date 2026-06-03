-- Kiosk Audio Analyzer — PostgreSQL 16 schema
-- Run as a superuser on a fresh DB, or as the owner role of the database.

CREATE EXTENSION IF NOT EXISTS pgcrypto;     -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS pg_trgm;       -- fuzzy transcript search

-- ---------------------------------------------------------------------------
-- locations: physical places where a kiosk lives
-- ---------------------------------------------------------------------------
CREATE TABLE locations (
    id              SERIAL PRIMARY KEY,
    code            TEXT NOT NULL UNIQUE,        -- e.g. 'tallinn-mustamae-01'
    name            TEXT NOT NULL,
    address         TEXT,
    timezone        TEXT NOT NULL DEFAULT 'Europe/Tallinn',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- devices: individual Raspberry Pis. One device may be moved between
-- locations over its life — recordings carry the location at capture time.
-- ---------------------------------------------------------------------------
CREATE TABLE devices (
    id              SERIAL PRIMARY KEY,
    device_uid      TEXT NOT NULL UNIQUE,        -- stable hardware id, e.g. CPU serial
    hostname        TEXT,
    location_id     INTEGER REFERENCES locations(id) ON DELETE SET NULL,
    api_token_hash  TEXT NOT NULL,               -- sha256(token); raw token only on the Pi
    last_seen_at    TIMESTAMPTZ,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_devices_location ON devices(location_id);

-- ---------------------------------------------------------------------------
-- recordings: one row per uploaded audio chunk (60–120 s of speech)
-- ---------------------------------------------------------------------------
CREATE TYPE recording_status AS ENUM (
    'uploaded',
    'transcribing',
    'transcribed',
    'failed',
    'discarded'
);

CREATE TABLE recordings (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id           INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    location_id         INTEGER REFERENCES locations(id) ON DELETE SET NULL,
    started_at          TIMESTAMPTZ NOT NULL,
    duration_ms         INTEGER NOT NULL,
    sample_rate_hz      INTEGER NOT NULL,
    codec               TEXT NOT NULL DEFAULT 'opus',
    bytes               INTEGER NOT NULL,
    object_key          TEXT NOT NULL,           -- path inside the object store
    status              recording_status NOT NULL DEFAULT 'uploaded',
    error               TEXT,
    retention_until     TIMESTAMPTZ,             -- GDPR delete-by date
    uploaded_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_recordings_device_started   ON recordings(device_id, started_at DESC);
CREATE INDEX idx_recordings_location_started ON recordings(location_id, started_at DESC);
CREATE INDEX idx_recordings_status_pending   ON recordings(status)
    WHERE status IN ('uploaded', 'failed');
CREATE INDEX idx_recordings_retention        ON recordings(retention_until)
    WHERE retention_until IS NOT NULL;

-- ---------------------------------------------------------------------------
-- transcripts: one row per successful transcription pass.
-- Multiple per recording is allowed (re-transcribed with a newer model).
-- ---------------------------------------------------------------------------
CREATE TABLE transcripts (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    recording_id    UUID NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    model           TEXT NOT NULL,               -- e.g. 'gpt-4o-transcribe'
    language        TEXT,                        -- ISO-639-1 detected by model
    text            TEXT NOT NULL,
    segments        JSONB,                       -- optional [{start, end, text}, ...]
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_transcripts_recording ON transcripts(recording_id);

-- Full-text + trigram search on transcript text
ALTER TABLE transcripts ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', coalesce(text, ''))) STORED;
CREATE INDEX idx_transcripts_tsv     ON transcripts USING GIN (tsv);
CREATE INDEX idx_transcripts_text_tg ON transcripts USING GIN (text gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- Convenience view: latest transcript per recording, joined with location.
-- This is the table you usually want for analytics.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_dialogs AS
SELECT
    r.id            AS recording_id,
    r.started_at,
    r.duration_ms,
    l.code          AS location_code,
    l.name          AS location_name,
    d.device_uid,
    t.language,
    t.model,
    t.text,
    t.created_at    AS transcribed_at
FROM recordings r
JOIN devices  d ON d.id = r.device_id
LEFT JOIN locations l ON l.id = r.location_id
LEFT JOIN LATERAL (
    SELECT * FROM transcripts tt
    WHERE tt.recording_id = r.id
    ORDER BY tt.created_at DESC
    LIMIT 1
) t ON TRUE;
