-- Viewing history for REMOTE posts (rule34, pixiv).
--
-- Local history lives in view_history(post_id INTEGER) and is joined to the
-- local posts table, so a remote id like 'r3413094187' can neither fit its type
-- nor resolve to a row. Same separation as remote_favorites.
CREATE TABLE IF NOT EXISTS remote_history (
  uid        TEXT PRIMARY KEY,      -- prefixed id as served: r34..., px...
  source     TEXT NOT NULL,         -- 'rule34' | 'pixiv'
  first_seen INTEGER NOT NULL,
  last_seen  INTEGER NOT NULL,
  views      INTEGER NOT NULL DEFAULT 1,
  payload    TEXT                   -- the post JSON, so the row survives CDN moves
);
CREATE INDEX IF NOT EXISTS idx_rhistory_last ON remote_history(last_seen DESC);
