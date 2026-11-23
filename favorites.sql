-- favorites, shared across devices and surviving restarts
CREATE TABLE IF NOT EXISTS favorites (
  post_id   INTEGER PRIMARY KEY,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fav_created ON favorites(created_at DESC);
