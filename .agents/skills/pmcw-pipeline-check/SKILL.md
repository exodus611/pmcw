---
name: pmcw-pipeline-check
description: "Use this whenever checking whether a scanner or ML run passed, which Actions step failed or is running, whether the ML challenger may replace rules, whether private publishing stayed atomic and quota-safe, or when the GitHub/Railway token expires (проверь прогон сканера, упавший шаг Actions, допуск модели вместо правил, квоту приватного репо, атомарный бандл, срок PAT), even if CI or OOS is not named. Read-only: never reruns workflows, publishes artifacts, promotes models, or merges."
---

# Проверка конвейера сканера и модели

## Что делает и когда срабатывает

Отвечает на пять вопросов одним read-only прогоном: какой именно workflow и run смотрим; на каком реальном шаге он стоит или упал; что говорит **настоящая** функция гейта `decide_promotion` (а не красивый WR); дошёл ли атомарный бандл до `pmcw-private` без потери протокольных файлов и без приватных workflows; сколько осталось до истечения PAT.

Срабатывает после пуша кода сканера/ML, по расписанию разбора прогона, на «почему watchlist не обновился», «можно ли включать модель», «не сгорела ли квота». Любая запись — `workflow_dispatch`/rerun, правка кода или настроек, публикация в `pmcw-private`, промоушен модели, merge веток — вне этого скилла и только по отдельной задаче владельца.

Границы с соседями: наш P/L копий на Railway, `EXPIRED` заявок и честный против exited-only WR кошельков из `/api/state` — sibling **`pmcw-copy-audit`** в `exodus611/polyquant-autopilot`; форма короткого RU-ответа — personal `owner-verdict-reply`. Общие правила старта, секретов и `checkpoint.py` живут в `AGENTS.md` и здесь не дублируются как второй источник.

Зависимости: Python 3.10+ stdlib + установленные зависимости `ml/` (`pandas`/`numpy`/`scikit-learn`, достаточные для импорта `ml/src/pmcw_ml/train.py`); публичный REST `exodus611/pmcw` без токена; локальный worktree `pmcw-private` для чтения дерева и JSON. Если импорт настоящего гейта невозможен — exit 2 `AUDIT_ERROR`, а не самодельная копия гейта.

## Шаги

1. **tight — Отделить workflow и зафиксировать головы.**
   Выполнить `python3 tools/resume.py --short`; в локальном `pmcw-private` сделать read-only `git fetch origin` и сверить `HEAD` с `origin/main` (не двигать ветку, если worktree грязный или нет fast-forward). Выбрать run строго с `path == ".github/workflows/daily-scan.yml"` (`pmcw daily scan + ML shadow`) или `.github/workflows/ml-hourly.yml`; `Project memory check` показывать отдельной строкой.
   Готово, когда записаны run id + `#run_number` + `head_sha` + `status/conclusion` дневного прогона, последний memory CI отдельно, `HEAD` и `origin/main` приватного репо.

2. **red — Прогнать один шов с реальным гейтом.**
   Сначала `python3 .agents/skills/pmcw-pipeline-check/scripts/check_pipeline_audit.py --self-test`, затем `python3 .agents/skills/pmcw-pipeline-check/scripts/check_pipeline_audit.py --live --private <путь-к-pmcw-private>`. При нехватке `pyarrow` для полного `pytest` использовать временный venv в `/tmp` и удалить его после проверки; сам шов `pyarrow` не требует.
   Готово, когда `SELFTEST_MEM_CI_NOTE_OK` + `SELFTEST_OK cases=3` и живой прогон даёт `PIPELINE_OK`, либо каждый `ERROR <КОД>` процитирован; незелёный memory CI выводится отдельной `NOTE MEMORY_CI_NOT_GREEN`, чтобы `PIPELINE_OK` не читался как зелёный `statefile.yml`. Exit `0` — без нарушений (идущий прогон остаётся `NOTE RUN_NOT_FINISHED`, не «зелёным завершением»); `1` — нарушения; `2` — аудит не выполнился. Не повторять один и тот же вызов более двух раз.

3. **map — Привязать шаги Jobs API к YAML `id:` и триггерам.**
   В Jobs API шаг `1` — служебный `Set up job`, а после YAML-шагов идут `Post …` и `Complete …` (номера могут прыгать на 39+). Поэтому сопоставление — по точному имени шага к `.github/workflows/daily-scan.yml`, с печатью обоих номеров: `API step N (YAML #M) id=<id>`. Упавший прогон → `RUN_FAILED(... apiN/yamlM:<id>=failure)`; завершённый прогон, чей `run_id` не совпадает с `run_status.json` в каталоге `ml/` приватного репо, → `RUN_ID_STALE` (сначала проверить `git fetch`, затем шаг 17 `run_status`).
   Готово, когда: (а) `on.push.paths` покрывает код (`scanner.py`, `ml/**`, `tests/**`, `publish_bundle_to_private_repo.py`, workflow) и **не** содержит `NOTES.md`, `AGENTS.md`, `CHANGELOG.md`, `docs/**`, `tools/**`, `.agents/**`; (б) все 19 `id:` уникальны; (в) `quota_guard`, `run_status`, `save_cache`, `cleanup` имеют `if: always()`; (г) каждый названный в ответе шаг указан с его `id`, а не только порядковым номером API.

4. **gate — Разобрать допуск модели по `train.py:598–653`, не по WR.**
   Шов импортирует `decide_promotion` и `PipelineConfig` из `ml/src/pmcw_ml/` и сверяет решение с `challenger_report.json.promotion`. Порядок веток (первая сработавшая решает): `status != "ok"` → `KEEP_CHAMPION`; `n_selected < min_oos_trades` (60) → `SHADOW_ONLY`; `mean_pnl_usd <= 0` → `REJECT_CHALLENGER`; `ci95_mean_pnl[0] <= 0` → `SHADOW_ONLY`; `stress_cost_ml.plus_2c.mean_ret <= 0` → `REJECT_CHALLENGER`; `ml.mean_ret <= signals.all_buy_everything_mean_ret_filled` (blind copy-all) → `REJECT_CHALLENGER`; при `rules_baseline.n_selected >= 20` и `ml.mean_ret <= rules.mean_ret` → `REJECT_CHALLENGER`; при `oos_metrics` champion **той же** `feature_schema_version` деградация `ml.mean_ret < 0.90 × prev` → `KEEP_CHAMPION`. Старая схема champion игнорируется `train.py:671–672` и помечается `SCHEMA_MISMATCH` в аудите.
   Готово, когда в ответе одновременно видны: `n_selected/min`, общий и средний PnL, CI95, стресс +2¢, blind copy-all, правила на тех же OOS-датах, разрез по категориям и точный `decision` + `reason`. `win_rate > 50%` условием гейта не является (`NOTE WR_NOT_A_GATE`).

5. **account — Проверить публикацию, бухгалтерию и квоту, не открывая секреты.**
   Шаг 15 `publish_bundle` обязан идти через `publish_bundle_to_private_repo.py` (Git Data API: `base_tree`, один коммит для изменённых файлов, `force: False`, до 5 повторов при гонке ref, пропуск блобов >950 KB) и только по allowlist 11 артефактов; N × Contents API PUT — `NON_ATOMIC_PUBLISH`. Служебный `run_status.json` + `run_logs.txt` публикуются шагом 17 отдельным коммитом. В `pmcw-private` должны сохраняться `NOTES.md`, `AGENTS.md`, `docs/master-block-v5.6.txt`, `docs/reference-v5.6.txt`, `tools/checkpoint.py`, `ml/README.md`; любой `.github/workflows/*.yml` или active workflow — `PRIVATE_WORKFLOWS_PRESENT`. Для подтверждённого коммита дополнительно `git diff --name-only <до>..<после> -- NOTES.md AGENTS.md docs tools ml/README.md .github` должен быть пуст.
   Бухгалтерия не переписывается в скилле: Data API **v2 only** (v1 = 410), учёт `REDEEMABLE_LOST` в честном WR/PF источника, курсор/JSON-формы → `pytest tests/test_v2_fixes.py`; атомарность и `base_tree` → `pytest tests/test_publish_bundle.py`; контракт карточек бота → `polyquant-autopilot` `tools/selftest.sh` T6–T7; `EXPIRED` ≠ убыток.
   Готово, когда `private_workflows=0` (0 оплачиваемых минут; точный остаток минут виден только владельцу в Settings → Billing, не выдумывать), протокольные файлы целы, тесты-владельцы зелёные, а PAT показан датой `2027-02-03T20:14:00Z` и числом дней (`≤30` дн. — `PAT_RENEWAL_DUE`, `<0` — `PAT_EXPIRED`) для GH `PRIVATE_REPO_TOKEN` и Railway `PMCW_GITHUB_TOKEN`.

6. **seam — Сохранить протокольные правки без лишнего сканирования.**
   Правки `.agents/**`, `NOTES.md`, `CHANGELOG.md` в `pmcw` безопасны для `main`: они не входят в `on.push.paths` `daily-scan.yml` и вызывают только публичный `statefile.yml` ($0). Перед push — `python3 tools/check_skills.py --strict`, `bash tools/selftest.sh`, шов скилла и `python3 tools/checkpoint.py --branch main … --strict-release --push`, затем `ls-remote` и проверка, что новый `daily scan` не стартовал.
   Готово, когда `check_state_sync --range` чист, удалённый SHA подтверждён, новых запусков сканера от протокольного коммита нет, а ответ начинается с итога и SHA.

## Правила владельца

- Только чтение: никаких rerun, ручных публикаций в `pmcw-private`, правок `rotation.json`, смены `min_oos_trades`, порогов или `champion/` ради зелёного отчёта.
- Сканер и ML остаются paper/shadow: клип $10, `entry_delay_s=12`, ценовой коридор 30–90¢, горизонт сигнала ≤168 ч, ≤1 нога на событие; live-торговля отдельно не разрешена.
- Экономия квоты: публичные standard runners стоят $0; общий приватный пул ~$12 / ~2,000 мин расходуют только workflows в приватных репо (PAT-push их триггерит) — поэтому `pmcw-private` держится без `.github/workflows`, а протокольные коммиты не трогают `on.push.paths` сканера.
- Секреты: токены никогда не читаются и не печатаются; Railway Project Token, переданный в чате, подлежит ротации владельцем.
- Данные Polymarket: Data API v2; Gamma — `events?slug=` с `conditionId` / `clobTokenIds` дочерних рынков; `markets?condition_ids=` ненадёжен.

## Примеры

**Хороший 1 — завершённый #26 после `fetch` (2026-12-07):**
`Прогон #26 (47895909545) @ 2fdbaf1: completed/success · run_status=совпадает`; `pmcw-private` `7fb1a68 → 2c615a2` (bundle, 10 файлов) `→ e37c343` (`run_status` + `run_logs`), `private_workflows=0`, протокольные файлы целы. Гейт: `SHADOW_ONLY · OOS selected 47 < min_oos_trades 60`; ML `total=-0.59 USD · mean_pnl=-0.0126 · CI95=[-1.5382, 1.4425] · WR=59.6% · PF=0.994`; `+2¢ total=-16.11`; правила `n=34, total=-6.99 USD` → `PIPELINE_OK`. Модель не активируется.

**Хороший 2 — прогон ещё идёт:**
`API step 11 (YAML #10) id=backfill: Incremental counterfactual backfill …` + `run_status.json ещё от прогона 47860096159 (16a2f18, success) — обновится на шаге run_status; не выдавать за #26` → `NOTE RUN_NOT_FINISHED`, exit 0, но в первой строке ответа честно «идёт шаг `backfill`», а не «прогон прошёл».

**Плохой — довериться первому run в списке, старому `run_status` и WR 60%:**
`NAIVE_PIPELINE_PROBE latest=#6 Project memory check=success run_status=success(47860096159) challenger_wr=60.0% -> falsely clean: True`.
Почему плохо: memory CI перепутан со сканером; `run_status` от #25 скрыл падение #26 на `backfill`; decoy `run_26_naive_decoy=success` не сверен с Jobs API; протокольные пути попали в `on.push.paths`; публикация развалилась на N PUT; записанное `PROMOTE_CHALLENGER` противоречит реальной `decide_promotion`; champion v1 смешан со schema v2; в приватном репо появился workflow и потерян `NOTES.md`.

## Формат вывода (для телефона)

1. **Итог:** статус daily-run (`#N`, id, короткий SHA, шаг `id` или `completed/conclusion`), SHA протокольного коммита/ветки, решение гейта одной строкой.
2. **Доказательство:** вставленные строки `SELFTEST_OK cases=3` и живого шва (`run_status` совпадает / нет, OOS-числа, `private_workflows`, `PIPELINE_OK` или `ERROR …`).
3. **Деньги и модель:** ML против правил на тех же датах, +2¢ стресс, CI95, категории; отдельно — memory CI.
4. **Границы и следующий шаг:** публичный rate-limit 60 запр./ч, минуты биллинга не читаются API, `pyarrow`/бинарники и секреты в git-истории вне JSON-шва; одно конкретное действие (например, «накопить OOS ≥60 и положительное ожидание; ничего не переключать»).

## Типовые сокращения и почему они не держатся

- Взять `runs[0]` или `run_status.json` из `ml/` приватного репо до `fetch` — ловится `WRONG_WORKFLOW` / `RUN_ID_STALE` / `RUN_DECOY_CONFLICT`; до `fetch` `e37c343` живой шов честно дал `ERROR RUN_ID_STALE(run_status=47860096159,daily=47895909545)`.
- Считать шаг по индексу `steps[api_number - 1]` — служебный `Set up job` сдвигает все номера на 1 и называет `backfill` шагом `train`; ловится проверкой `id=backfill` / `YAML #10` / `API step 11`.
- Скопировать условия гейта в скрипт — расходятся при следующей правке `train.py`; шов импортирует `decide_promotion` и падает с exit 2, если импорт невозможен.
- Оценить модель по WR или одному удачному дню — `WR_NOT_A_GATE`; решают объём OOS, ожидание после slippage, CI95, +2¢ стресс, blind copy-all, правила и champion.
- Дублировать проверки Data v2 / `REDEEMABLE_LOST` вторым парсером в скилле — два источника истины; скилл привязывает их к `tests/test_v2_fixes.py` и бот T6–T7.
- Добавить `NOTES.md` или `.agents/**` в `on.push.paths` ради «полноты CI» — каждый чекпоинт начнёт гонять сканер и PAT-push в приватный репо; ловится `TRIGGER_PATH_PROTOCOL`.

## Проверка скилла

`python3 .agents/skills/pmcw-pipeline-check/scripts/check_pipeline_audit.py --self-test` — три кейса из `evals/cases.json`: trap (11 ошибок), исторический слепок #26 `in_progress` (`API step 11 / YAML #10 / id=backfill`) и завершённый #26 (`e37c343`, `run_status=совпадает`, `47 < 60`) + `tests/test_pipeline_audit_fetch.py` (4 memory-прогона выше #26). Живой прогон: `--live --private /home/user/repos/pmcw-private`. Полные тесты репо: `pytest tests ml/tests -q` (в venv `-e ./ml` + `pyarrow>=25,<26` — `47 passed`: `tests/` 26 + `ml/tests` 21), `bash tools/selftest.sh` (`7/0/0`), `python3 tools/check_skills.py --strict`. Прогон второй LLM без скилла не запускался и не симулировался.

## Changelog

- 2026-12-07 — Создан по `confirm_3` (строка 2, приоритет 4; ответ интервью `railway_audit` + `yes_table`). Кейсы 1–2 записаны до проверок; до реализации уточнён код trap `RUN_FAILED` вместо `RUN_NOT_FINISHED` (`revision_note`), позже добавлен регрессионный слепок #26 (`revision_note_2`). До (red): `NAIVE_PIPELINE_PROBE latest=#6 Project memory check=success run_status=success(47860096159) challenger_wr=60.0% -> falsely clean: True`; первый запуск упал с exit 2 `AUDIT_ERROR AuditInputError: missing real gate module: /home/user/repos/pmcw/.agents/ml/src/pmcw_ml/train.py` (`parents[3]` → исправлено на `parents[4]`); затем индексная привязка шагов выдала `шаг 11 train (Incremental counterfactual backfill (PIT, Railway replay parity))` и `SELFTEST_FAIL honest_in_progress_and_shadow_only: rc=0 errors=[] missing=['id=backfill', 'YAML #10', 'API step 11']`. После (green): `SELFTEST_RED_CAUGHT stale_run_status_and_memory_ci: TRIGGER_PATH_PROTOCOL(NOTES.md), … RUN_FAILED(#26 id=47895909545 conclusion=failure failed=api11/yaml10:backfill=failure), RUN_ID_STALE…, SCHEMA_MISMATCH…, PROMOTION_MISMATCH…, PRIVATE_PROTOCOL_LOST(NOTES.md), PRIVATE_WORKFLOWS_PRESENT…`, `SELFTEST_CLEAN_OK honest_in_progress_and_shadow_only`, `SELFTEST_CLEAN_OK completed_run_26_matched`, `SELFTEST_OK cases=3`. Живой прогон до `fetch`: `ERROR RUN_ID_STALE(run_status=47860096159,daily=47895909545)`; после `fetch` + ff `7fb1a68..e37c343`: `Прогон #26 (47895909545) @ 2fdbaf1: completed/success · run_status=совпадает`, `SHADOW_ONLY · OOS selected 47 < min_oos_trades 60`, `PIPELINE_OK`. LLM-прогон без скилла не выполнялся; непокрытое — в `evals/cases.json`. Follow-up same day: red `SELFTEST_FAIL memory_ci_note: notes=['WR_NOT_A_GATE(WR=59.6% не отменяет n=47<60, mean_pnl=-0.0126, plus_2c=-0.0343)']` after real memory CI #7 `47900536486` (`edec26c`) returned `completed/startup_failure` with `jobs total: 0` / `billable: {}` → added `NOTE MEMORY_CI_NOT_GREEN`, green `SELFTEST_MEM_CI_NOTE_OK #7 startup_failure surfaced next to PIPELINE_OK` + `SELFTEST_OK cases=3`. Follow-up 22:02–22:08Z (live window blind spot): после #9 memory CI четыре `Project memory check` (#9,#8,#7,#6) вытеснили #26 из `/actions/runs?per_page=4`, живой шов дал `ERROR DAILY_RUN_MISSING` / `PIPELINE_FAIL (1)` при живом #26 `completed/success`. Red (`tests/test_pipeline_audit_fetch.py`, без сети, mock `_gh_json`): `AssertionError: blind to daily #26: ['DAILY_RUN_MISSING']`, `1 failed`, `RED_CONFIRMED`. Fix: слияние общей страницы с лентами `workflows/daily-scan.yml/runs?per_page=2` и `workflows/statefile.yml/runs?per_page=5` (дедуп по `id`, `jobs_url` только для daily, ≤2 jobs-запроса) + `NOTE MEMORY_CI_RECENT_NOT_GREEN` для незелёных memory-прогонов за новым `success`. Green: `47 passed, 1 warning` (`tests` + `ml/tests`), `SELFTEST_MEM_CI_NOTE_OK #7 startup_failure surfaced next to PIPELINE_OK`, `SELFTEST_OK cases=3`; live: `Прогон #26 (47895909545) @ 2fdbaf1: completed/success · run_status=совпадает`, `NOTE MEMORY_CI_RECENT_NOT_GREEN(#7 47900536486 @ edec26c = completed/startup_failure; последний #9 = completed/success)`, `PIPELINE_OK`.
