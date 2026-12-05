# pmcw

Simple public-scanner / private-data pipeline:

```text
Public GitHub repo: scanner code
          ↓ GitHub Actions once per day
Scan Polymarket wallets
          ↓ HTTPS + private repo token
Private GitHub repo: watchlist.json
          ↓
Dashboard reads the private file
```

No Railway scanner. No webhook. No public watchlist.

## Public repository contains

- `scanner.py`
- `publish_to_private_repo.py`
- `config.json`
- `.github/workflows/daily-scan.yml`
- documentation

## Private repository contains

- `watchlist.json` — updated by GitHub Actions;
- any other private data you want.

The workflow does not commit `watchlist.json` to the public repository and does not upload Artifacts.

## GitHub Actions setup

In the **public repository**, add these Actions secrets:

```text
PRIVATE_REPO_TOKEN=...
PRIVATE_REPO=your_github_username/your_private_repo
```

Create a fine-grained GitHub token with access only to the private repository:

- **Contents: Read and Write**
- **Metadata: Read**

The workflow uses:

```text
PRIVATE_BRANCH=main
PRIVATE_WATCHLIST_PATH=watchlist.json
```

## Schedule

The workflow runs daily at **04:00 UTC** and can also be started manually:

**Actions → pmcw daily scan → Run workflow**

## Local run

```bash
pip install -r requirements.txt
python scanner.py --config config.json --output-dir .scan-output
PRIVATE_REPO_TOKEN=... PRIVATE_REPO=owner/private-repo \
  python publish_to_private_repo.py .scan-output/watchlist.json
```

## Dashboard

Your dashboard reads `watchlist.json` from the private repository using its existing GitHub integration or a read-only token.

The file contains only wallets that passed the filters, with score, PnL, rank, holding time, and copyability metrics.

## Notes

- `watchlist.json` is not stored in this code archive.
- `.scan-output/` is ignored by Git.
- The scanner prints only counts and statistics, not the watchlist contents.
- The private repository token stays only in GitHub Actions secrets.
