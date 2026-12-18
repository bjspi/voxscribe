# Changelog

## 2026-12-18

### Groq key rotation

- `api.keys.groq` accepts a list of keys. Transcription, quality passes and
  rephrasing start at the next key per request (round robin).
- On HTTP 429 the request moves on to the next free key at once. The limited
  key is locked for Groq's `Retry-After`, or for
  `recovery.groq_rate_limit_cooldown_seconds` (60) without one.
- When every key is locked, a request waits up to
  `recovery.groq_rate_limit_max_wait_seconds` (20) for the next free key, then
  fails fast so `provider_fallback` can take over.
- With several keys, a key Groq rejects (401/403) is skipped for an hour.
- The Groq SDK's own retries are off; the key pool and `recovery.retry_count`
  handle them. A single configured key keeps working as before.

## 2026-12-12

### Transcription and delivery

- Release the sender's pending slot even if SDK setup fails, a download is
  cancelled or the error reply itself fails. Later voices can flush again.
- Cancel and await the parallel quality check when its parent is cancelled or
  fails. An SDK call already executing in a worker thread may still finish.
- Reject failed or empty voice downloads before transcription. Treat whitespace
  from the rephrasing provider as an empty result and apply the configured
  fallback policy.
- Split inline text by UTF-16 length, preserving paragraph boundaries where
  possible. Long tokens and emoji now fit within the 3,000-unit body budget.
  Drop blank chunks and combine a short final fragment with the next paragraph.
- Keep original voices when a reply fails partway through. Already delivered
  parts remain visible. Distinguish rephrasing errors, delivery failures and
  cleanup errors so one failed deletion does not interrupt the remaining ones.

### Performance and maintenance

- Download audio into a memory buffer and close it after obtaining the upload
  bytes. This removes temporary audio files and the extra disk round trip.
- Reuse bounded SDK connection pools keyed by credentials and endpoint. Build
  clients off the event loop and avoid initializing unused rephrasing providers.
  Transcription still supports the configured alternate provider.
- Apply Ruff formatting to tracked Python files. No settings migration is needed.

### Verification

The offline suite covers cancellation, empty audio, key changes, fallback
selection, oversized tokens, emoji, partial delivery and failed cleanup.
Run `python -m unittest discover -s tests`, `ruff check .`, `ruff format --check .`
and `mypy src bot.py` from the repository root.
