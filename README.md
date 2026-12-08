Purpose: Public PMCW wallet scanner, honest rotation ledger, and point-in-time ML shadow pipeline; private artifacts publish only to exodus611/pmcw-private.
Status — verified 2026-12-08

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

- `scanner.py`, `rotation_tracker.py`, `replay_closed.py`, `replay_signals.py`, `export_ml_inputs.py`
- `publish_bundle_to_private_repo.py` (one atomic Git Data commit) and `publish_to_private_repo.py`
- `config.json`, `ml-config.json`, `ml/` (`pmcw-ml` v0.2.0: PIT features, purged walk-forward, Champion–Challenger gate, book logger)
- `.github/workflows/daily-scan.yml` (daily 04:00 UTC + path-filtered push), `ml-hourly.yml` (every 2 h at :17 odd UTC), `statefile.yml` (memory + R1–R6 + skills gate)
- `NOTES.md`, `ARCHITECTURE.md`, `DECISIONS.md`, `AGENTS.md`, `docs/` (Master Block v5.6), `tools/`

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


## Устойчивость shortlist

Перед сканированием Actions читает предыдущий приватный `watchlist.json` только
для принятия решения о составе; после сканирования файл полностью перезаписывается.
Временная копия удаляется шагом cleanup и не попадает в артефакты.

- Кошелёк, который снова прошёл фильтры, остаётся независимо от новых баллов.
- Отсутствие адреса в discovery не считается провалом: старый состав сохраняется.
- Первый провал запускает `watchlist_state=GRACE`; по умолчанию grace — 10 дней.
- После grace кандидат заменяет просевшего только если лучше минимум на 5 баллов
  **и** минимум на 10% относительно его последнего score.
- Если сильной замены нет, просевший остаётся: grace — минимальный срок, а не
  повод подставить слабого новичка на следующем прогоне.
- Не более двух новых адресов за прогон; всего не более пяти.
- Политика задаётся в `config.json` → `watchlist_policy`.

Таким образом список не нагромождается ежедневно и не выселяет работающие
кошельки из-за одного шумного дня. Метрики и состояние grace хранятся только
в приватном watchlist.


## Жёсткий отбор коротких кошельков (2026-12-06)

- LIVE-позиций: **1–4**; уже истёкшие записи API не учитываются.
- Максимальный срок любой LIVE-позиции: **7 дней**.
- Медианное удержание по последним CLOSED-позициям: не более **7 дней**.
- Структурные нарушения (`too_many_open_positions`, `long_open_position`,
  `holding_period_too_long`, `no_live_open_positions`) удаляют кошелёк сразу,
  без grace period. Grace остаётся только для ухудшения прибыльности.
- Discovery combines three sources: repeated PnL leaderboard wins, recent large BUY flow, and wallets trading liquid Gamma markets that end within the next 7 days.
- До 3000 кандидатов за прогон; структурные нарушения отсекаются до тяжёлых проверок.
- Скоринг предпочитает частые короткие циклы: рост до 12 заполнений/час и удержание 12–72 часа.
- Дополнительно проверяются последние CLOSED-позиции: win rate, profit factor, медианный PnL сделки и размер выборки.
- Максимальная просадка — 50%, минимальный возраст истории — 45 дней; текущий стакан должен иметь спред ≤3¢ и глубину ≥$100 в пределах 2¢ (10× клип $10).
- Активные кошельки из предыдущего watchlist принудительно перепроверяются каждый прогон, даже если не попали в discovery.
- `blocked_addresses` позволяет немедленно снять кошелёк после плохого paper/L2 результата; такие адреса не получают новых сигналов.
- Дополнительно scanner читает публичный `/api/state` production и автоматически блокирует кошелёк после **5 закрытых копий с доходностью ≤−10%**. Это отделяет качество нашего копирования от красивых lifetime-метрик источника.

## Trade-level replay

`replay_closed.py` пересчитывает realized PnL последних CLOSED-позиций на клип $10.
`replay_signals.py` проверяет циклы «первый подходящий BUY → первый SELL/расчёт».
Оба скрипта — только screening proxy: исторического стакана нет, поэтому maker-fill
и dead-bid stop не моделируются. Фактические paper/L2 копии имеют приоритет.


`scan_stats.json` с причинами отклонения, счётчиками источников discovery и полными
метриками ближайших near misses также публикуется в приватный репозиторий. В публичный
репозиторий и артефакты Actions он не попадает.
