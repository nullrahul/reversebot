-- Migration v0019: Persist Polymarket Protocol V2 market routing metadata on markets table.
ALTER TABLE markets ADD COLUMN protocol_version TEXT DEFAULT 'v1';
ALTER TABLE markets ADD COLUMN neg_risk INTEGER DEFAULT 0;
