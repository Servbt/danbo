-- followed tags/artists; kind lets one table serve both
CREATE TABLE IF NOT EXISTS follows (
  kind       TEXT NOT NULL,     -- 'tag' | 'artist'
  name       TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (kind, name)
);
