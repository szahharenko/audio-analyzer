-- Helper: register a new kiosk device and mint a token.
--
-- Usage (in psql):
--
--   \set TOKEN `openssl rand -hex 32`
--   \set UID 'pi-01-abcd1234'
--   \set LOC 'tallinn-mustamae-01'
--   \i register_device.sql
--
-- Then print :TOKEN — that's what you paste into the Pi's config.toml.
-- The DB stores only the sha256 hash; the raw token never lives on the server.

WITH loc AS (
    SELECT id FROM locations WHERE code = :'LOC'
)
INSERT INTO devices (device_uid, location_id, api_token_hash, hostname)
SELECT :'UID', loc.id, encode(digest(:'TOKEN', 'sha256'), 'hex'), :'UID'
FROM loc
RETURNING id, device_uid, location_id;
