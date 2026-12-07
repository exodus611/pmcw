# Changelog

Status — verified 2026-12-07

- 2026-12-07 — T0 Master Block v5.6: installed memory trio, `AGENTS.md`, verbatim `docs/` texts, `.agents/skills/` + `.claude/skills` symlink, `tools/` (pre-commit statefile 7d + check_skills + releasecheck secrets/archives, normalized exodus611 origin check, non-empty failed-push handoff) and public `.github/workflows/statefile.yml` (`max-age-days: 7`, R1–R6 push range, `check_skills --strict`). Core v5.6 wins over reference §12/S5 on inline skill changelogs and in-place retirement.
- 2026-12-07 — `16a2f18`: bounded backfill universe, cold-start bootstrap from `pmcw-private`, run #25 (`47860096159`) green → `pmcw-private@3d625f9` / `fde0ee9`.
- 2026-12-07 — `52da5ba`…`bf3bb24`: Data API v2 accounting/cursor fixes, `pmcw-ml` v0.2.0 shadow pipeline, RU rotation ledger and self-contained dashboard.
- 2026-12-07 — Forward fix to `9a77f39`: `checkpoint.py` matched porcelain-collapsed untracked directories (`docs/`, `tools/`) literally, leaving false `dirty_files`; staged `dir/` prefixes are now covered and T6 tests an untracked T0 scaffold (red `6/1/0` → green `7/0/0`).
- 2026-12-07 — Owner approved fast-forward `31c661e → 2fdbaf1` to `main`: `Project memory check` `47895909625` `SUCCESS`; `pmcw daily scan + ML shadow` run #26 `47895909545` started `2026-12-07T18:53:19Z` (public `$0`; result pending at save time). Fixed shell-expanded `$0` wording in `Next-Action`.
- 2026-12-07 — Add read-only skill `pmcw-pipeline-check` (owner `confirm_3`): executable seam calling real `decide_promotion`, Jobs API `Set up job`-aware step-id mapping, trigger-path / atomic-bundle / private-tree / quota / PAT guards; red naive & path & step-offset probes → `SELFTEST_OK cases=3`; run #26 `47895909545` verified `completed/success` with private `2c615a2`+`e37c343` (protocol files untouched, 0 workflows). Paths do not trigger `daily-scan.yml`.
