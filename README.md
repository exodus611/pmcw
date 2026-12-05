# pmcw

Public code for a private Polymarket wallet scanner.

The repository contains only the scanner code. The valuable output — `watchlist.json` — is never committed here. GitHub Actions sends it directly to your private Railway bot over HTTPS and then deletes the local copy.

```text
Public GitHub repo: code only
          ↓
GitHub Actions: daily scan
          ↓ HTTPS + secret
Private Railway bot: watchlist stays here
```

## What is public

- `scanner.py`
- `config.json`
- `.github/workflows/daily-scan.yml`
- `private_webhook_receiver_example.py`
- documentation

## What is never public

- `watchlist.json`
- `scan_stats.json`
- `watchlist.md`
- webhook secret
- Railway credentials
- private keys or seed phrases

The workflow does not commit scanner output and does not upload Artifacts.

## Setup

1. Create a public repository named `pmcw`.
2. Upload the files from this folder.
3. In your Railway bot, add a private POST endpoint, for example:

```text
POST /pmcw/watchlist
Authorization: Bearer YOUR_SECRET
```

4. In Railway, set:

```text
PMCW_WEBHOOK_SECRET=your_long_random_secret
MIN_WATCHLIST_SCORE=70
```

5. In GitHub repository settings, add two Actions secrets:

```text
PRIVATE_WATCHLIST_WEBHOOK=https://your-bot.up.railway.app/pmcw/watchlist
PRIVATE_WATCHLIST_SECRET=your_long_random_secret
```

6. Run **Actions → pmcw daily scan → Run workflow** once.

The workflow runs daily at **04:00 UTC**.

## Railway endpoint example

`private_webhook_receiver_example.py` contains a minimal FastAPI receiver:

```python
@app.post("/pmcw/watchlist")
async def receive_watchlist(request: Request, authorization: str | None = Header(default=None)):
    if authorization != f"Bearer {SECRET}":
        raise HTTPException(status_code=401)

    payload = await request.json()
    # Validate and store payload in memory.
```

Before copying a trade:

```python
if not wallet_allowed(source_wallet):
    skip("wallet is not in the private pmcw watchlist")
```

The example keeps the last good watchlist in memory and rejects empty payloads.

## Security model

- HTTPS protects data in transit.
- A long random bearer secret protects the private endpoint.
- The secret exists only in GitHub Actions secrets and Railway environment variables.
- The scanner prints only counts and statistics, not the watchlist contents.
- Temporary output is removed even if delivery fails.

This is standard secret-based protection. No system can promise absolute protection against every possible compromise, but the watchlist is not exposed in the public repository or GitHub logs.

## Local run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scanner.py --config config.json --output-dir .scan-output
```

The local `.scan-output` folder is ignored by Git.

## Limitations

- Daily scan, not real-time signals.
- GitHub scheduled jobs may be delayed.
- Public API rate limits can still cause retries.
- Passing filters means candidate, not guaranteed profit.
- Paper trading is still required before real size.
