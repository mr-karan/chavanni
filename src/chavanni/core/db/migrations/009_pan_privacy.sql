-- Chavanni schema v9: encrypt PANs at rest and keep only a keyed token + masked form active (#209).

ALTER TABLE pans ADD COLUMN pan_masked TEXT NOT NULL DEFAULT '';
ALTER TABLE pans ADD COLUMN pan_enc BLOB;
