#!/usr/bin/env python3
"""Skills library gate (S1-S5, W3-W5) for Master Block v5.6."""

import argparse
import datetime
import json
import pathlib
import re
import sys
from typing import Dict, List, Set, Tuple

NAME_RE = re.compile(r"^[a-z0-9-]{1,64}$")
RESERVED_WORDS = {"anthropic", "claude", "openai", "chatgpt", "google", "gemini"}
TRIGGER_HINTS = (
    "use this", "whenever", "when ", "trigger", "fires", "invoke",
    "применяй", "используй", "когда",
)
PATH_TOKEN_RE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})`")
MD_LINK_RE = re.compile(r"\]\((?!https?://|mailto:|#)([A-Za-z0-9_./-]+)\)")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CL_DATE_RE = re.compile(r"^\s*-\s*(\d{4}-\d{2}-\d{2})\s+(?:—|--|-)\s+\S+", re.MULTILINE)
RETIRE_WORD_RE = re.compile(r"retir|вывед|снят|архив", re.IGNORECASE)
MAX_ACTIVE = 12


def valid_ymd(value: str) -> bool:
    if not DATE_RE.match(value or ""):
        return False
    try:
        d = datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return d <= datetime.datetime.now(datetime.timezone.utc).date()


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str, bool]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, False
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text, False
    fm: Dict[str, str] = {}
    cur_key = None
    for ln in lines[1:end_idx]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if not ln.startswith(" ") and ":" in ln:
            k, v = ln.split(":", 1)
            cur_key = k.strip()
            fm[cur_key] = v.strip().strip('"').strip("'")
        elif cur_key and ln.startswith("  "):
            fm[cur_key] = (fm[cur_key] + " " + ln.strip()).strip()
    body = "\n".join(lines[end_idx + 1 :])
    return fm, body, True


def parse_registry(readme_path: pathlib.Path) -> Dict[str, Dict[str, str]]:
    """Read live table rows plus in-place retirement records below the table."""
    rows: Dict[str, Dict[str, str]] = {}
    if not readme_path.is_file():
        return rows
    for ln in readme_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = ln.strip()
        if s.startswith("|") and s.endswith("|"):
            cols = [c.strip() for c in s.strip("|").split("|")]
            if len(cols) < 5:
                continue
            name_col = cols[0].strip("` ")
            status_col = cols[4].strip("` ").lower()
            if name_col.lower() in ("name", "skill", "---") or set(name_col) <= {"-", ":"}:
                continue
            if status_col == "retired":
                reason = cols[5] if len(cols) > 5 else cols[1]
                rows[name_col] = {"last_verified": cols[3].strip(), "status": "retired", "reason": reason}
            else:
                rows[name_col] = {"last_verified": cols[3].strip(), "status": status_col, "reason": ""}
            continue
        m = re.match(r"^(?:-\s*)?Retired:\s*`?([a-z0-9-]+)`?\s+(?:—|--|-)\s*(\d{4}-\d{2}-\d{2})\s+(?:—|--|-)\s*(.+)$", s, re.IGNORECASE)
        if m:
            rows[m.group(1)] = {"last_verified": m.group(2), "status": "retired", "reason": m.group(3).strip()}
    return rows


def split_inline_changelog(body: str) -> Tuple[str, str, bool]:
    """Return (procedure_body, changelog_text, changelog_is_last_h2)."""
    headings = list(re.finditer(r"^##\s+(.+?)\s*$", body, flags=re.MULTILINE))
    for idx, h in enumerate(headings):
        if h.group(1).strip().lower() == "changelog":
            end = headings[idx + 1].start() if idx + 1 < len(headings) else len(body)
            is_last = idx + 1 == len(headings)
            return body[: h.start()], body[h.end() : end], is_last
    return body, "", False


def main() -> int:
    ap = argparse.ArgumentParser(description="Check .agents/skills folders and inline changelog registry (S1-S5, W3-W5).")
    ap.add_argument("--root", default=".agents/skills", help="Skills directory path")
    ap.add_argument("--skills", default=None, help="Alias for --root")
    ap.add_argument("--strict", action="store_true", help="Treat W3-W5 warnings as failures")
    ap.add_argument("--json", dest="json_path", default=None, help="Write JSON report")
    ap.add_argument("--quiet", action="store_true", help="Suppress output when clean")
    args = ap.parse_args()

    repo_root = pathlib.Path.cwd().resolve()
    skills_dir = pathlib.Path(args.skills or args.root)
    if not skills_dir.is_absolute():
        skills_dir = repo_root / skills_dir

    findings: List[Dict[str, str]] = []

    def add(folder: str, code: str, severity: str) -> None:
        findings.append({"folder": folder, "check": code, "severity": severity})

    if not skills_dir.is_dir():
        add(str(args.skills or args.root), "S5", "error")
    else:
        reg = parse_registry(skills_dir / "README.md")
        seen_folders: Set[str] = set()
        active_folders: List[str] = []
        active_descs: List[Tuple[str, Set[str]]] = []

        for child in sorted(skills_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("_") or child.name.startswith("."):
                continue
            fname = child.name
            seen_folders.add(fname)
            skill_md = child / "SKILL.md"
            meta = reg.get(fname)
            if not skill_md.is_file():
                add(fname, "S1", "error")
                if not meta:
                    add(fname, "S5", "error")
                continue

            raw = skill_md.read_text(encoding="utf-8", errors="replace")
            fm, body, ok_fm = parse_frontmatter(raw)
            proc_body, cl_body, cl_is_last = split_inline_changelog(body)
            nm = fm.get("name", "").strip()
            desc = fm.get("description", "").strip()
            status = (meta or {}).get("status", "")

            if not ok_fm or not nm or not desc:
                add(fname, "S1", "error")

            if nm != fname or not NAME_RE.match(nm or "") or any(rw in (nm or "").split("-") for rw in RESERVED_WORDS) or len(desc) > 1024:
                add(fname, "S2", "error")

            desc_low = desc.lower()
            body_norm = " ".join(proc_body.split()).lower()
            desc_norm = " ".join(desc.split()).lower()
            has_trigger = any(h in desc_low for h in TRIGGER_HINTS)
            is_body_copy = bool(desc_norm and body_norm and (desc_norm == body_norm or body_norm.startswith(desc_norm)))
            if not has_trigger or is_body_copy:
                add(fname, "S3", "error")

            candidates: Set[str] = set()
            for m in PATH_TOKEN_RE.finditer(proc_body):
                tok = m.group(1)
                if "/" in tok and not tok.startswith("/") and not tok.startswith("http") and "..." not in tok and "<" not in tok:
                    candidates.add(tok)
            for m in MD_LINK_RE.finditer(proc_body):
                tok = m.group(1).split("#")[0].strip()
                if tok:
                    candidates.add(tok)
            for rel_p in sorted(candidates):
                if not (child / rel_p).exists() and not (repo_root / rel_p).exists():
                    add(fname, "S4", "error")
                    break

            # S5: registry agreement + single-source inline ## Changelog at the end of SKILL.md
            has_sidecar = any(p.name.lower() == "changelog.md" for p in child.iterdir() if p.is_file())
            cl_dates = CL_DATE_RE.findall(cl_body)
            if (
                not meta
                or status not in ("draft", "active", "retired")
                or not valid_ymd(meta.get("last_verified", ""))
                or not cl_body.strip()
                or not cl_is_last
                or has_sidecar
            ):
                add(fname, "S5", "error")
            elif status == "retired":
                retired_logged = any(
                    DATE_RE.match(d or "") and RETIRE_WORD_RE.search(line)
                    for line in cl_body.splitlines()
                    for d in [CL_DATE_RE.match(line).group(1) if CL_DATE_RE.match(line) else ""]
                )
                if not meta.get("reason") or not retired_logged:
                    add(fname, "S5", "error")
            elif status == "active":
                active_folders.append(fname)

            if len(body.splitlines()) > 500:
                add(fname, "W3", "warning")

            has_scripts = (child / "scripts").is_dir() or (child / "tests").is_dir()
            if not has_scripts and not cl_dates:
                add(fname, "W5", "warning")

            if status == "active" and desc:
                words = {
                    w for w in re.findall(r"[a-z0-9]{4,}", desc_low)
                    if w not in {"this", "when", "whenever", "with", "from", "that", "even"}
                }
                if words:
                    active_descs.append((fname, words))

        for rname, rmeta in reg.items():
            if rmeta["status"] in ("active", "draft") and rname not in seen_folders:
                add(rname, "S5", "error")
            elif rmeta["status"] not in ("active", "draft", "retired"):
                add(rname, "S5", "error")

        if len(active_folders) > MAX_ACTIVE:
            add("README.md", "S5", "error")

        for i in range(len(active_descs)):
            for j in range(i + 1, len(active_descs)):
                f1, w1 = active_descs[i]
                f2, w2 = active_descs[j]
                union = w1 | w2
                if union and (len(w1 & w2) / len(union)) > 0.72:
                    add(f2, "W4", "warning")

    seen_pairs = set()
    deduped = []
    for f in findings:
        key = (f["folder"], f["check"])
        if key not in seen_pairs:
            seen_pairs.add(key)
            deduped.append(f)

    for f in deduped:
        print(f"{f['folder']} {f['check']}")

    if args.json_path:
        pathlib.Path(args.json_path).write_text(json.dumps(deduped, indent=2) + "\n", encoding="utf-8")

    failing = [f for f in deduped if f["severity"] == "error" or (args.strict and f["severity"] == "warning")]
    if not deduped and not args.quiet:
        print("check_skills: clean")
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
