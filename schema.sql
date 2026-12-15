-- danbo schema v1
-- Design goals (from the historical build's hard-won lessons):
--   * store the tag string ONCE per post, never three URL columns (the 52 GB -> 22 GB fix)
--   * derive all CDN URLs from md5 + file_ext at query time
--   * FTS5 over posts.tags, index-only via an external-content table
--   * separate small tags table for autocomplete with category + post_count
--   * coverage table so holes are impossible to record silently

PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;

CREATE TABLE IF NOT EXISTS posts (
  id          INTEGER PRIMARY KEY,
  created_at  INTEGER NOT NULL,          -- unix epoch, from API
  md5         TEXT,                      -- nullable (some posts have none)
  ext         TEXT,
  size        INTEGER,
  w           INTEGER,
  h           INTEGER,
  rating      TEXT,                      -- g s q e
  score       INTEGER,
  favs        INTEGER,
  pending     INTEGER DEFAULT 0,
  deleted     INTEGER DEFAULT 0,
  source      TEXT,                      -- truncated to 512 chars on ingest
  tags        TEXT NOT NULL              -- full tag_string, space separated
);

-- external-content FTS: indexed once, content read back from posts.tags
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
  tags,
  content='posts',
  content_rowid='id',
  tokenize="unicode61 tokenchars '_'"
);

-- keep FTS in sync without relying on the caller
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
  INSERT INTO posts_fts(rowid, tags) VALUES (new.id, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, tags) VALUES ('delete', old.id, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, tags) VALUES ('delete', old.id, old.tags);
  INSERT INTO posts_fts(rowid, tags) VALUES (new.id, new.tags);
END;

-- autocomplete dictionary, refreshed independently of the crawl
CREATE TABLE IF NOT EXISTS tags (
  name      TEXT PRIMARY KEY,
  category  INTEGER NOT NULL DEFAULT 0,  -- 0 general 1 artist 3 copyright 4 character 5 meta
  post_count INTEGER NOT NULL DEFAULT 0, -- GLOBAL count from the API: use for ranking
  local_count INTEGER NOT NULL DEFAULT 0 -- count within this archive only
);

-- measured coverage per 50k-id band: no holes can be silently recorded
CREATE TABLE IF NOT EXISTS coverage (
  band_lo   INTEGER PRIMARY KEY,
  fetched   INTEGER NOT NULL DEFAULT 0,   -- posts actually received
  last_id   INTEGER,                      -- lowest id confirmed inside band
  complete  INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT
);

-- sort/planner indexes
CREATE INDEX IF NOT EXISTS idx_posts_score  ON posts(score DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_new    ON posts(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_rating ON posts(rating, score DESC);
CREATE INDEX IF NOT EXISTS idx_tags_count   ON tags(post_count DESC, name);
CREATE INDEX IF NOT EXISTS idx_tags_cat     ON tags(category, post_count DESC);

-- TAG-SEARCH-INDEX: makes autocomplete prefix search index-only.
-- suggest() runs `name LIKE 'x%' ORDER BY post_count DESC`. With only
-- idx_tags_count, SQLite could not use the name range and walked all 1.4M rows:
-- 55-85ms per tier. This composite lets it satisfy both the prefix range and
-- the ranking from one index, which measured 0.1-0.4ms. COLLATE NOCASE matches
-- LIKE's default case-insensitivity, so results are identical.
CREATE INDEX IF NOT EXISTS idx_tags_name_pc ON tags(name COLLATE NOCASE, post_count DESC);

