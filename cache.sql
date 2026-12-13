-- Media cache + viewing history + favourite preservation.
--
-- Why: the archive stores metadata only; every thumb/sample/original is fetched
-- live from cdn.donmai.us. When Danbooru deletes a post those URLs 404 and the
-- media is gone forever. Caching on view keeps a copy of anything actually
-- looked at, and favourites get kept at the highest quality we can.

-- One row per cached file. A post can have several (thumb + sample + original).
CREATE TABLE IF NOT EXISTS media_cache (
  post_id    INTEGER NOT NULL,
  kind       TEXT NOT NULL,          -- 'thumb' | 'thumb720' | 'sample' | 'original'
  path       TEXT NOT NULL,          -- relative to the media dir
  bytes      INTEGER NOT NULL,
  mime       TEXT,
  sha256     TEXT,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (post_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_cache_post ON media_cache(post_id);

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
