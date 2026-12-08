# PMCW — project notes

Status — verified 2026-12-08

## Goal

Находить коротких копируемых кошельков Polymarket (живые позиции ≤7 дней, честный учёт скрытых проигрышей, ликвидность для клипа $10) и публиковать атомарный приватный watchlist + ротацию + ML-shadow в `exodus611/pmcw-private` для paper/L2 бота. Definition of done для ML-перехода из тени: все шесть OOS-гейтов зелёные одновременно; до этого allowlist меняют только детерминированные правила сканера.

## Repository map

- `scanner.py` — discovery (3 источника), 7-ступенчатый отбор, честный WR/PF, `blocked_addresses` + динамический блок по Railway `/api/state`.
- `rotation_tracker.py` — идемпотентный RU-журнал ротации, причины, accounting alerts, `DASHBOARD.html/md` (`profile_url` = абсолютный `https://polymarket.com/profile/<addr>`, строки ~300 и ~768).
- `publish_bundle_to_private_repo.py` — один атомарный Git Data commit в `pmcw-private` (`base_tree`, пропуск неизменённых blob, `force: false`).
- `export_ml_inputs.py`, `load_previous_watchlist.py`, `load_private_artifact.py` — входы бэкфилла/скоринга и холодный bootstrap из приватного репозитория.
- `replay_closed.py`, `replay_signals.py` — screening-реплеи $10 без исторического стакана.
- `ml/` — `pmcw-ml` v0.2.0: `accounting`, `backfill`, PIT `features`, `train` (CopyEVModel + purged walk-forward + gate), `score`, `book_logger`; `ml/README.md` содержит исторический срез v3 (38 тестов / 2,127 строк) — обновляется вместе с `ml/examples/` в side-ветке.
- `tests/`, `ml/tests/` — 46 offline unit-тестов.
- `.github/workflows/` — `daily-scan.yml`, `ml-hourly.yml`, `statefile.yml` (публичный runner, $0).
- `NOTES.md`, `ARCHITECTURE.md`, `DECISIONS.md`, `CHANGELOG.md`, `AGENTS.md`, `docs/`, `tools/`, `.agents/skills/` — память и протокол Master Block v5.6.

## Now

- 2026-12-08T06:10:08Z — W1-B зелёный (57 passed = 36 tests + 21 ml/tests): red 5 failed -> green. Пыль (cur_val<=0.01 или <min_val при cur_price<=0.02, алиас cur_price) не считается живой; снимок 0/5 живых у действующего кошелька не обнуляет экономику/score (ранний выход только для новичков >max(20,5*max_open) или >30д); snapshot_filter_codes требуют 3 подряд подтверждений; readd_cooldown_hours=24 и max_changes_per_day=2 через recently_removed+change_log; write_outputs пишет change_summary_ru (1 строка только при реальной смене), watchlist schema v3 и таблицу Медиана%/Нетто-EV%/PnL-оборот

## In flight

- T0 v5.6: первый чекпойнт идёт в `main` (протокольные пути не запускают `daily-scan.yml`, публичный runner $0). Отдельно в `agent-complete/*` — копирование чистых `pmcw-ml/examples/` (5 файлов) в `ml/examples/` и пометка в `ml/README.md`, что цифры v3 (38 тестов / 2,127 сигналов / 11 OOS) исторические, актуальный срез — run #25.
- Run #25 (`47860096159`, `16a2f18` → `pmcw-private@3d625f9`/`fde0ee9`, `2026-12-07T16:15:14Z`): **5,730** сигналов (v3: 2,127). Challenger OOS: 60 queued / **30 selected**, mean **−6.44%**, **−$19.31**, WR 60%, PF 0.74, CI95 **[−$2.68, +$1.20]**, +1/+2/+3¢: −$24.23 / −$28.97 / −$33.53 → **`SHADOW_ONLY`**. Rules baseline: 24 сделки, +$7.37, CI [−$1.87, +$2.28]; blind: −18.43%.
- Выходы (`matrix_prematch_7d`, n=2,239): legacy `railway` −6.55% (maker) / −4.97% (taker+1¢) против `hold` **+3.63% / +3.08%**; на OOS-60 `railway` −6.44%/−3.89% против `hold` +30.52%/+19.07%; in-play (3,399) под legacy −23.2% → в боте v2 pre-match без +45% cap, in-play на паузе.
- Watchlist `2026-12-07T16:02:24Z`: 665 оценено, **2/5** (`TuotuoGood`, `ZZXZZ`). `primm` снят (`no_live_open_positions`); `fg383dgjdflk2` — ручной + динамический блок (5 наших копий −$26.29); `quqqq` `RETIRED` (честный WR 55% против 100% exited-only, 45 lost −$28,907.93); кандидат `GetsOnBase` `too_young` (WR 61.8% против 100%, 21 lost −$368,764.60).

## Decisions

- Seam fix 2026-12-07 22:06Z (`1112b1d`, `pmcw-pipeline-check`): при ≥4 `Project memory check` над `daily-scan` общий `/actions/runs?per_page=4` слеп (`ERROR DAILY_RUN_MISSING` при живом #26 `success`). Red `tests/test_pipeline_audit_fetch.py` → merge лент `workflows/daily-scan.yml/runs?per_page=2` + `workflows/statefile.yml/runs?per_page=5` (jobs только для daily, ≤2 вызова) + `MEMORY_CI_RECENT_NOT_GREEN` за новым `success`. Green: `47 passed` (`tests/` 26 + `ml/tests` 21; ранее «46» включало `ml/tests`), `SELFTEST_OK cases=3`, `selftest 7/0/0`, `releasecheck 0 fail / 0 warn`, live #26 `PIPELINE_OK` + `NOTE MEMORY_CI_RECENT_NOT_GREEN(#7 … startup_failure; последний #9 = completed/success)`. Memory CI #10 `47930410926` (`1112b1d`) = `completed/success`; `daily-scan` **#27 `47930410725` (`1112b1d`, `event=push` по `tests/**`)** запущен `22:06:37Z` — на момент записи `in_progress`, не выдавать за завершённый; public runner $0.
- Concept audit 2026-12-07 21:57Z (`/home/user/CONCEPT_AUDIT_RU.md`, read-only; конфиг/код сканера пока не менялись до «да» владельца): `TuotuoGood` прошёл с PnL/оборот all-time **0.92%** ($11,058 / $1,199,389), медианным закрытым плюсом **$4.44** при медианной сделке **$38.78** и `ml_max_ev=−1.69%`, т.к. `score` (`scanner.py:1048–1090`) не считает % return на позицию, PnL/оборот или чистый EV после 12с+1.2¢+fee, насыщает WR на 65%, мерит медиану в $ без знаменателя и бонусит `fills_per_hour`, а `min_median_closed_pnl_usd=0.0`. Второй активный — `0x465aCE…9619` (медиана +$18.45 при сделке $68.30 ~27%, PnL/vol 22.9%, но hold 57.2ч, open horizon 125.1ч, depth $389.79; 2 наших `MAKER_A` `EXPIRED`, $0); `ZZXZZ` выкинут через 2ч58м (`16:02→19:00Z`) за `too_many_open_positions` при `open_live=2` в ML-слое. Фактические смены набора адресов `watchlist.json`: **06.12 = 11** (`primm` 4× за 29 мин, `quqqq` 9 мин), **07.12 = 2**, **05.12 = 0**. Superseded: мгновенный hard-kick без grace по `no_live_open_positions`/`too_many_open_positions`/`long_open_position` (`stabilize_watchlist`, `scanner.py:1206`) и подсчёт `positions?include_archived=true` без фильтра пыли/закрытого рынка (390+367 из 642 reject-причин). OOS dataset (#26, 1931 paired `taker+1c` fills): текущий выход `railway` **−9.03%** против `mirror +0.47%` / `hold +0.86%` (mean gap **−9.48 п.п.**; `take_profit −21.49 п.п.`, `time_stop −10.74 п.п.`; `primm`: railway −4.43% vs hold +29.09%). Диагностика (не независимый тест): `w_med_ret<2%` минус при всех политиках; `25–50%`: hold +1¢ +16.11% / +2¢ +11.73%. CI: memory #8 `47901019471` (`83f7be9`) = `completed/success` (#7 `startup_failure`, jobs=0); `ml-hourly.yml` `active` с `52da5ba`, но `total_count=0` за 15:17/17:17/19:17Z → `needs validation`, ручной dispatch только по команде владельца.
- Skill `.agents/skills/pmcw-pipeline-check/SKILL.md` (2026-12-07, active, priority 4/5, owner `confirm_3`): read-only seam `scripts/check_pipeline_audit.py` сверяет `on.push.paths` и 19 YAML `id:` с Jobs API (учитывая служебный `Set up job` / `Post …`), вызывает настоящую `decide_promotion` + `PipelineConfig` из `ml/src/pmcw_ml/`, проверяет `SCHEMA_MISMATCH`, атомарный allowlist бандла, целостность `pmcw-private` (`NOTES.md`/`AGENTS.md`/`docs/`/`tools/`/`ml/README.md`), `private_workflows=0` и PAT `2027-02-03T20:14:00Z`; `SELFTEST_OK cases=3`, run #26 `47895909545` success → private `2c615a2`+`e37c343` (`PIPELINE_OK`, OOS `47<60` `SHADOW_ONLY`). Sibling `pmcw-copy-audit` в боте; Data v2 / `REDEEMABLE_LOST` остаются за `tests/test_v2_fixes.py` + бот T6–T7; `.agents/**` не триггерит daily-scan.
- Install record v5.6 (2026-12-07, T0, Mode A): `block_version: "5.6"`, verifiable in `docs/master-block-v5.6.txt` (sha256 `1aa887fb…a2bc`) and `docs/reference-v5.6.txt` (sha256 `4fc479b7…d067`); memory `NOTES.md`, `max-age-days: 7` (HEAD `16a2f18` committed `2026-12-07`); vendored `statefile` v0.2.3 `8e9dc90f98ee181b885fec72ce7f771b66d60057` (sha256 `05df0320f20c9bbd0d8c6829bb196e5333061ac92ed6a33df6d519ad4bf24b99`) + `releasecheck` v0.1.1 `b565180b141658b5370225f10e3775b50c36059e` (sha256 `36a114a231d51f9546f29a38365a3e040e5d133971f09147204227e11af36be0`), verified against action repos 2026-12-07; `self-test` in `polyquant-autopilot` before copying tools: `passed=7 failed=0 pending=0` (local run recorded in first checkpoint); `.github/workflows/statefile.yml` installed (public $0); `releasecheck: pending` (no versioned release dir + build command); `third_party_review.py` / `check_block.py` not installed (`master-block`/`exodus-memory` HTTP 404 unauthenticated, free reviewer keys unset → independent review not run); `.agents/skills/README.md` `0` active skills, `.claude/skills -> ../.agents/skills`, routing table awaits owner confirmation; core v5.6 supersedes reference §12/S5 sidecar changelog and `_retired/` move.
- Архитектура и пороги отбора/ML: `DECISIONS.md`; правила бота-потребителя: `polyquant-autopilot/PMCW.md`.
- Пуш изменений под `ml/**`, `tests/**`, `scanner.py` и др. в `main` запускает `daily-scan.yml` и публикацию в `pmcw-private` → по v5.6 идёт через `agent-complete/*` без явного «да» владельца.

## Dead ends

- Холодный неограниченный бэкфилл упирался в 45-минутный таймаут (#22–#24 cancelled); исправлено ограничением вселенной + bootstrap `58b97cf` + warm cache (#25 success).
- Data API v1 — HTTP 410; `/v2/positions?status=CLOSED` без `sort_by=TIMESTAMP` сортирует `REALIZED_PNL DESC` и завышает WR; учёт только `CLOSED` прячет `REDEEMABLE_LOST`.
- Polymarket V2 Gamma: `markets?condition_ids=` теряет V2-строки, singular `condition_id=` не фильтрует — точный lookup только через `events?slug=` + child `conditionId`/`clobTokenIds`.
- CI-ловушки (исправлены): неэкранированный `pytest>=8,<9` в shell, дубли step `id:`, отсутствие `.ml-state` перед cache save, падение `pyarrow 26` в потоках.
- `releasecheck links` в `pmcw`: `ml/README.md` ссылается на `examples/SAMPLE_REPORT.md` и `examples/ml_scores_example.json`, отсутствующие в дереве `pmcw` — вердикт `confirmed` (doc-дефект, не secret); файлы найдены в `/home/user/pmcw-ml/examples/` и переносятся side-веткой. JS-шаблон `${esc(w.profile_url)}` в генерируемом приватном дашборде — `rejected` (абсолютный URL из `rotation_tracker.py:300`).

## Next three tasks

1. Запушить T0 v5.6 в `main`, затем side-веткой `agent-complete/*` перенести `ml/examples/` (5 файлов) и пометить исторический срез v3 в `ml/README.md`; прогнать `releasecheck --strict-release` до 0 fail.
2. Установить T0 v5.6 в `exodus611/pmcw-private` без workflows; после следующего `ml-hourly` прогона убедиться, что bundle-паблишер сохранил протокольные файлы (`base_tree`).
3. Накапливать OOS challenger `30 → ≥60` selected trades и наблюдать первые v2 `MAKER_A`/`TAKER_B` копии; до `2027-02-03 20:14 UTC` ротировать `PRIVATE_REPO_TOKEN` (Actions) вместе с Railway `PMCW_GITHUB_TOKEN`.

## External services

- Polymarket Data API v2, Gamma API, CLOB `/books` — публичные рынки, сделки, позиции, расчёты, стаканы.
- GitHub (`exodus611/pmcw` public; `exodus611/pmcw-private` private) — Actions runner/cache и приватное хранилище артефактов.
- Railway (`polyquant-autopilot`) — read-only потребитель `pmcw-private` и публичный `/api/state` paper-копий для динамического блока.

## Recent sessions

- 2026-12-08 — Red test_stability anti-churn 5 failed/1 passed -> green 57 passed total: dust filter (+cur_price alias), tracked wallets keep full economics/score on 0-live snapshot (early exit only for extreme untracked >max(20,5x) or >30d), snapshot_filter_codes need 3 consecutive scans, readd_cooldown_hours=24 + max_changes_per_day=2 via recently_removed/change_log, single-line change_summary_ru, watchlist schema v3 + net-% columns
- 2026-12-08 — Red test_net_return_gate 4 failed -> green 4 passed; 51 passed total (30 tests + 21 ml/tests). v2 cost basis total_size*avg_price verified on live TuotuoGood rows (+0.8435%/+1.8002%); filters min_median_closed_return_pct=15, max_tiny_gain_share=0.35, min_pnl_to_volume_pct=5, min_conservative_net_ev_pct=0 (fail-closed on missing basis); score rewards % return & price upside instead of raw $ median and fills/hr; fix 0.0-or-1.0 share penalty bug; config moves open-position snapshot codes out of instant hard_filter_codes
- 2026-12-07 — 1112b1d red->green: 4 memory runs hid daily #26 in per_page=4 -> per-workflow feeds + MEMORY_CI_RECENT_NOT_GREEN(#7); 47 passed (26 tests + 21 ml/tests), releasecheck 0 fail/0 warn, memory CI #10 47930410926 success; daily-scan #27 47930410725 in_progress at 22:08Z (public $0)
