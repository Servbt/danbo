-- Favourites for REMOTE posts (rule34, pixiv).
--
-- Local favourites live in `favorites(post_id INTEGER)` and the favourites view
-- joins them to the local `posts` table, so a remote id like 'r3419495601'
-- cannot go in there: it is not an integer and there is no local row to join.
-- Keeping them separate also means the local favourites view can never try to
-- render a remote id as a Danbooru post.
CREATE TABLE IF NOT EXISTS remote_favorites (
  uid        TEXT PRIMARY KEY,      -- prefixed id as served: r34..., px...
  source     TEXT NOT NULL,         -- 'rule34' | 'pixiv'
  created_at INTEGER NOT NULL,
  payload    TEXT                   -- the post JSON, so the row survives a CDN change
);
CREATE INDEX IF NOT EXISTS idx_rfav_created ON remote_favorites(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rfav_source  ON remote_favorites(source);
