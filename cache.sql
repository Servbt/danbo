-- Temporary browsing cache, viewing history and legacy favorite snapshots.

-- One row per cached file. A post can have several (thumb + sample + original).
CREATE TABLE IF NOT EXISTS media_cache (
  post_id    INTEGER NOT NULL,
  kind       TEXT NOT NULL,          -- 'thumb' | 'thumb720' | 'sample' | 'original' | 'ugoira'
  path       TEXT NOT NULL,          -- relative to the media dir
  bytes      INTEGER NOT NULL,
  mime       TEXT,
  sha256     TEXT,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (post_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_cache_post ON media_cache(post_id);
CREATE INDEX IF NOT EXISTS idx_cache_path ON media_cache(path);
CREATE INDEX IF NOT EXISTS idx_cache_fifo ON media_cache(created_at);

-- Viewing history: what was opened, when, and how many times.
CREATE TABLE IF NOT EXISTS view_history (
  post_id    INTEGER PRIMARY KEY,
  first_seen INTEGER NOT NULL,
  last_seen  INTEGER NOT NULL,
  views      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_history_last ON view_history(last_seen DESC);

-- Favourite preservation: a durable copy that survives even if the post row is
-- ever pruned. Stores the payload the UI needs so a favourite still renders
-- after the source disappears.
CREATE TABLE IF NOT EXISTS preserved_favorites (
  post_id     INTEGER PRIMARY KEY,
  fav_at      INTEGER NOT NULL,
  payload     TEXT NOT NULL,         -- JSON snapshot of the post payload
  media_kinds TEXT,                  -- comma list of kinds cached locally
  complete    INTEGER NOT NULL DEFAULT 0
);
