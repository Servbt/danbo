# Danbooru API Authentication Setup

Authenticating (a login + API key) lets your crawler pull the same metadata
that a logged-in user gets. It is **optional**: without it the crawler still
runs fully anonymously.

> **`gold` is a user *level*, not a rating.** The rating enum is `g` `s` `q` `e`.
> (danbooru renamed the `safe` rating to `g`/"General" in 2022.) Searching
> `rating:gold` returns ordinary posts rated `g`/`s`/`q`/`e` — there is no
> `gold` rating tier.

## Quick Setup

1. **Get your API credentials:**
   - Log in to https://danbooru.donmai.us
   - Go to Account > Settings > API
   - Generate a new API key (or use existing)

2. **Set environment variables:**
   ```bash
   export DANBO_API_LOGIN="your_username"
   export DANBO_API_KEY="your_api_key"
   ```

3. **Run the crawler:**
   ```bash
   python crawl.py
   ```

## Alternative: Use setup script

```bash
python setup_auth.py
```

This will create a `.env` file with your credentials.

## What this enables

With authentication, your crawler can now access:
- **All metadata** visible to your account's level
- **Higher rate limits** from Danbooru's API
- Full `file_url` on every rating tier

## The "gold-gated content" gap (no account needed to fix it)

danbooru **blanks `md5`** on posts carrying a *restricted tag* (`loli`,
`shota`, `toddlercon`) to anyone below the Gold user level. The Gold upgrade is
currently **unpurchasable** (Stripe banned danbooru's merchant in 2022), so most
accounts never see it. This app derives every CDN image URL from `md5`
(`search.py:urls`), so a blank `md5` means the post **displays with no image**.
- The `md5` is the md5 of the **source file itself**, so it can be recovered
  anonymously by re-downloading the post's `source` and hashing it.

### `recover_md5.py` — recover md5 for an existing archive

```bash
DANBO_DB=/path/to/danbooru.db python recover_md5.py            # dry run (logs only)
DANBO_DB=/path/to/danbooru.db python recover_md5.py --apply    # write to DB
```

- **Anonymous** — no API key required.
- **Resumable & idempotent** — only posts still missing an `md5` are touched;
  re-running fixes new restricted-tag posts as they appear.
- Wired into the live crawl too: `crawl.py:upsert` recovers md5 before it
  writes, so a fresh crawl fills these in automatically.

## Security note

Keep your `.env` file private and never commit it to version control. Add it to `.gitignore`:

```
.env
```

## Rating tiers

- `g` - General (was `safe`)
- `s` - Sensitive
- `q` - Questionable
- `e` - Explicit
- Restricted-tag content (`loli`/`shota`/`toddlercon`) is md5-blanked for
  non-Gold users; recover it with `recover_md5.py` above.
