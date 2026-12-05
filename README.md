# pmcw

Private daily scanner for Polymarket wallets that may be suitable for copy trading.

The scanner runs in **GitHub Actions**, writes `watchlist.json` into this private repository, and your existing Railway bot reads that file through the GitHub API.

No always-on scanner service, database, Railway token, private key, or seed phrase is required.

## Repository name

`pmcw` — **Polymarket Copy Wallet**.

The repository is intended to be **private** because the filters, scoring logic, and watchlist are valuable.

## What it checks

- repeated winning positions across categories;
- all-time / 30d / 7d PnL;
- all-time leaderboard rank, with top-1000 wallets excluded by default;
- PnL without the single best trade;
- dependence on maker/taker rebates and rewards;
- number of markets and fills;
- share of short 5m/15m crypto markets;
- share of markets where the wallet buys both outcomes;
- maker share in the latest trade sample;
- median holding time from recent closed positions;
- current trading frequency and last activity;
- drawdown from the daily PnL curve;
- optional current spread/depth check through the CLOB order book.

## Files

- `scanner.py` — main scanner;
- `config.json` — discovery settings, filters, and score thresholds;
- `.github/workflows/daily-scan.yml` — daily GitHub Actions workflow;
- `watchlist.json` — machine-readable output for the Railway bot;
- `watchlist.md` — human-readable table;
- `scan_stats.json` — rejected wallets and reasons;
- `railway_integration_example.py` — example reader for a private repository;
- `.env.example` — required Railway environment variables.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scanner.py --config config.json --output-dir .
```

Quick reduced test:

```bash
python scanner.py \
  --config config.json \
  --categories crypto,sports \
  --periods month,week \
  --max-candidates 12 \
  --output-dir ./test-output
```

## Create the private GitHub repository

1. Create a new **private** repository named `pmcw`.
2. Upload all files from this folder.
3. Open **Actions → pmcw daily scan** and enable the workflow if GitHub asks.
4. Run it once manually: **Actions → pmcw daily scan → Run workflow**.
5. After the run, the repository will contain updated:
   - `watchlist.json`
   - `watchlist.md`
   - `scan_stats.json`

The workflow runs daily at **04:00 UTC**. GitHub can delay scheduled workflows by several minutes or longer under load.

## GitHub permissions

### For GitHub Actions

The workflow uses the automatic `GITHUB_TOKEN` with:

```yaml
permissions:
  contents: write
```

This lets the action commit and push the updated watchlist. You do not need to create a token for this part.

### For the Railway bot

Create a **fine-grained personal access token** with:

- Repository access: only `pmcw`;
- Permissions:
  - **Contents: Read**;
  - **Metadata: Read** (usually selected automatically).

Store it in Railway as:

```text
GITHUB_TOKEN
```

Also set:

```text
WATCHLIST_REPO=YOUR_GITHUB_USERNAME/pmcw
WATCHLIST_REF=main
MIN_WATCHLIST_SCORE=70
```

Never commit the token to the repository.

## Connect the Railway bot

Use `railway_integration_example.py` as the base integration.

Core logic:

```python
import base64
import json
import os
import time

import requests

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
WATCHLIST_REPO = os.environ["WATCHLIST_REPO"]  # e.g. yourname/pmcw
WATCHLIST_REF = os.getenv("WATCHLIST_REF", "main")
MIN_SCORE = float(os.getenv("MIN_WATCHLIST_SCORE", "70"))


def load_watchlist():
    url = f"https://api.github.com/repos/{WATCHLIST_REPO}/contents/watchlist.json"
    response = requests.get(
        url,
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        params={"ref": WATCHLIST_REF, "_": int(time.time())},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    raw = base64.b64decode(payload["content"]).decode("utf-8")
    return json.loads(raw)


def allowed_wallets():
    data = load_watchlist()
    return {
        wallet["address"].lower(): wallet
        for wallet in data.get("wallets", [])
        if wallet.get("passed") and wallet.get("score", 0) >= MIN_SCORE
    }
```

Before executing a copied trade:

```python
if source_wallet.lower() not in allowed_wallets():
    skip("wallet is not in the current pmcw watchlist")
```

Refresh the list:

- once at bot startup;
- every 6 hours;
- optionally after each successful GitHub Actions run.

## Important: keep the last good list

If GitHub is unavailable or returns an empty/bad response, the Railway bot must keep using the last successfully loaded watchlist in memory.

Do not treat a failed request as an empty watchlist.

## Why private repository + GitHub API

A private repository protects:

- filter logic;
- scoring weights;
- current watchlist;
- scan statistics;
- rejected-wallet reasons.

The Railway bot reads the file with a read-only token. The scanner does not know the Railway token, and the Railway bot does not need write access to GitHub.

## Consequences and limitations

1. **Daily, not real-time.** Good for choosing wallets; not a trade-signal stream.
2. **GitHub cron can be delayed.** Usually minutes, sometimes longer.
3. **Shared GitHub IP.** The scanner uses conservative concurrency and retries, but the public API can still return `429`.
4. **Private repo needs a read token in Railway.** Without it, the bot cannot read `watchlist.json`.
5. **Public data only.** The scanner cannot see private copier counts or prove that a wallet belongs to a human.
6. **Forward test is still required.** Passing filters means candidate, not guaranteed profit.
7. **Edge decays.** Review weekly and remove wallets after repeated negative months or strategy drift.
8. **No secrets in this repository.** Tokens, private keys, seed phrases, and `.env` files stay outside Git.
9. **Railway remains the execution layer.** It still needs spread, slippage, sizing, dedupe, and risk controls.

## Suggested production settings

Start with:

- `max_candidates: 120`;
- `concurrency: 4`;
- `max_watchlist: 20`;
- `MIN_WATCHLIST_SCORE=70` in Railway;
- watchlist refresh every 6 hours;
- paper trading for 4–6 weeks before real size.

Then tune `config.json` to your bankroll, categories, and execution speed.
