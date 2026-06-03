# Kiosk Audio Analyzer

Records dialogs at physical kiosks (Raspberry Pi + USB mic), transcribes them with OpenAI `gpt-4o-transcribe`, and stores transcripts in central PostgreSQL for cross-location analysis. Handles Estonian / Russian / English automatically.

See `ARCHITECTURE.md` for the design and rationale.

## Hardware per kiosk

- Raspberry Pi 4B 4 GB
- Official 5 V / 3 A USB-C PSU (cheap PSUs cause undervolting and corrupt SD cards)
- A2-class 32 GB SD card, **or** a USB 3 SSD for 24/7 service (recommended for >3 months uptime)
- USB microphone — a few that work well in kiosks: Jabra Speak 410/510 (omnidirectional, echo-cancelling), Samson Go Mic, Movo MV1, Rode VideoMicro USB
- Wired Ethernet if available; WiFi works but is the most common failure mode

## Server

One small VPS is enough for ~10 kiosks. Hetzner CPX21 (€5/mo) is sized right. You also need:
- An S3-compatible bucket (Hetzner Object Storage, Backblaze B2, AWS S3, or MinIO on the same box)
- An OpenAI API key with access to `gpt-4o-transcribe`
- A domain pointing to the server's IP (Caddy gets a free TLS cert automatically)

## Deploy — server side

```bash
# On the server, as root
git clone <your repo> /opt/kiosk
cd /opt/kiosk/server

cp .env.example .env
$EDITOR .env            # fill in passwords, domain, S3, OPENAI key

# Caddy reads the domain from this env var
echo "INGEST_DOMAIN=ingest.yourdomain.com" >> .env

docker compose up -d
docker compose logs -f app worker
```

Verify:
```bash
curl https://ingest.yourdomain.com/healthz
# -> {"ok":true}
```

## Add a location and a device

```bash
docker compose exec -e PGPASSWORD=$POSTGRES_PASSWORD postgres \
    psql -U kiosk -d kiosk -c \
    "INSERT INTO locations (code, name, address) VALUES \
     ('tallinn-mustamae-01', 'Mustamäe Keskus #1', 'Tammsaare tee 104a');"

# Mint a token (paste this into the Pi's config.toml)
TOKEN=$(openssl rand -hex 32)
docker compose exec -e PGPASSWORD=$POSTGRES_PASSWORD postgres \
    psql -U kiosk -d kiosk -v TOKEN="$TOKEN" \
    -v UID="pi-01-$(date +%s)" -v LOC="tallinn-mustamae-01" \
    -f /docker-entrypoint-initdb.d/register_device.sql
echo "Pi token: $TOKEN"
```

Save the printed token — you cannot recover it later (only the hash is kept).

## Deploy — Pi side

Flash **Raspberry Pi OS Lite 64-bit (Bookworm)**, boot, log in over SSH.

```bash
sudo apt update && sudo apt install -y git
git clone <your repo> /tmp/kiosk
sudo bash /tmp/kiosk/pi/install.sh
```

Edit the config:
```bash
sudo nano /etc/kiosk-recorder/config.toml
# Set: api_token, server.url, audio.input_device

# Find the mic name:
arecord -L | grep -A1 USB
# Typical value:  plughw:1,0
```

Start it:
```bash
sudo systemctl start kiosk-recorder
journalctl -u kiosk-recorder -f
```

After `Reboot`, the service starts automatically on power-on.

## Verifying end-to-end

Talk to the mic for ~10 seconds, wait ~30 seconds, then on the server:

```bash
docker compose exec postgres psql -U kiosk -d kiosk -c \
    "SELECT started_at, location_code, language, left(text, 80) \
     FROM v_dialogs ORDER BY started_at DESC LIMIT 5;"
```

You should see your test phrase.

## Querying for analysis

The `v_dialogs` view is the friendly entry point:

```sql
-- Recent dialogs at one location
SELECT started_at, language, text
FROM v_dialogs
WHERE location_code = 'tallinn-mustamae-01'
ORDER BY started_at DESC
LIMIT 100;

-- Search transcripts (full-text)
SELECT started_at, location_code, ts_headline('simple', text, query) AS snippet
FROM v_dialogs, plainto_tsquery('simple', 'tere hommikust') AS query
WHERE to_tsvector('simple', text) @@ query
ORDER BY started_at DESC;

-- Talk volume per location per day
SELECT date_trunc('day', started_at) AS day,
       location_code,
       sum(duration_ms) / 60000.0 AS minutes_of_speech
FROM v_dialogs
GROUP BY 1, 2
ORDER BY 1 DESC, 2;
```

## GDPR / retention

Raw audio is auto-deleted after `AUDIO_RETENTION_DAYS` (default 30). Add a small cron job on the server:

```sql
-- runs nightly via a separate cron container or pg_cron
DELETE FROM recordings
WHERE retention_until < now()
RETURNING object_key;
-- Feed object_key list into an S3 delete-objects call.
```

Erasure request from a data subject:
```sql
DELETE FROM recordings
WHERE started_at >= '2026-04-12'
  AND started_at <  '2026-04-13'
  AND location_id = (SELECT id FROM locations WHERE code='tallinn-mustamae-01');
-- transcripts cascade via FK ON DELETE CASCADE
```

You also need physical signage at each kiosk — see `ARCHITECTURE.md` § GDPR.

## Cost (10 kiosks, ~4 h speech/day)

- OpenAI transcription: ~$430/month
- Hetzner CPX21 server: €5/month
- Hetzner Object Storage 100 GB: €5/month

Linear in number of kiosks × speech minutes/day. VAD is the lever — it's the difference between $430/mo and $2600/mo at 10 sites.

## Repository layout

```
pi/
  recorder.py               # capture, VAD, queue, upload
  config.example.toml       # per-kiosk settings
  kiosk-recorder.service    # systemd unit (auto-start)
  install.sh                # provisions a fresh Pi
  requirements.txt
server/
  app.py                    # FastAPI ingest
  worker.py                 # arq transcription worker
  schema.sql                # Postgres tables + view
  register_device.sql       # mint a token for a new Pi
  docker-compose.yml        # postgres + redis + app + worker + caddy
  Caddyfile                 # auto-TLS reverse proxy
  Dockerfile
  .env.example
  requirements.txt
ARCHITECTURE.md             # design + rationale
README.md                   # this file
```
