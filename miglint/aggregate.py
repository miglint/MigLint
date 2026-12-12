"""Aggregate, anonymous statistics over many repositories.

Design constraints (deliberate):
  * the output never contains repository names, URLs, file paths or SQL text;
  * per-repo rows (optional) carry no identifier and are shuffled;
  * clones are shallow, read-only, deleted right after the scan; nothing is executed;
  * no issue, PR or comment is ever created anywhere: this module only reads.
"""
from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
import time
from collections import Counter as C

from .rules import RULES
from .scan import ScanResult, scan

_GIT_URL_OK = ("https://",)


def clone(url: str, dest: str, timeout: int = 180) -> bool:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
    cmd = ["git", "-c", "core.symlinks=false", "-c", "core.hooksPath=/dev/null", "clone",
           "--quiet", "--depth", "1", "--no-tags", "--single-branch", "--", url, dest]
    try:
        subprocess.run(cmd, check=True, env=env, timeout=timeout,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def _row(res: ScanResult) -> dict:
    by_rule = C(f.rule for f in res.findings)
    errors = sum(1 for f in res.findings if f.severity == "error")
    return {
        "dialect": res.dialect,
        "tools": sorted({"flyway" if s == "flyway" else "liquibase" for s in res.files}),
        "formats": dict(res.files),
        "migration_units": res.units,
        "findings": len(res.findings),
        "errors": errors,
        "by_rule": {r: by_rule.get(r, 0) for r in RULES},
    }


def run(targets: list, dialect: str = "auto", max_repos: int = 50, min_units: int = 1,
        delay: float = 1.0, log=print) -> dict:
    rows = []
    failed = 0
    no_migrations = 0
    todo = targets[:max_repos]
    for idx, target in enumerate(todo, start=1):
        log(f"[{idx}/{len(todo)}] scanning")          # never log the target itself
        if os.path.isdir(target):
            res = scan(target, dialect)
        elif target.startswith(_GIT_URL_OK):
            tmp = tempfile.mkdtemp(prefix="miglint-")
            try:
                if not clone(target, os.path.join(tmp, "r")):
                    failed += 1
                    continue
                res = scan(os.path.join(tmp, "r"), dialect)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            time.sleep(delay)
        else:
            failed += 1
            continue
        if res.units < min_units:
            no_migrations += 1
            continue
        rows.append(_row(res))
    random.shuffle(rows)
    return {"summary": summarize(rows, len(todo), failed, no_migrations), "rows": rows}


def summarize(rows: list, requested: int, failed: int, no_migrations: int) -> dict:
    n = len(rows)
    units = sum(r["migration_units"] for r in rows)

    def block(sel: list) -> dict:
        k = len(sel)
        u = sum(r["migration_units"] for r in sel)
        out = {"repos": k, "migration_units": u,
               "repos_with_any_finding": sum(1 for r in sel if r["findings"]),
               "repos_with_any_error": sum(1 for r in sel if r["errors"]), "rules": {}}
        for rid in RULES:
            hits = sum(r["by_rule"][rid] for r in sel)
            out["rules"][rid] = {
                "repos_affected": sum(1 for r in sel if r["by_rule"][rid]),
                "findings": hits,
                "per_1000_units": round(1000 * hits / u, 1) if u else 0.0,
            }
        return out

    return {
        "requested": requested, "analyzed": n, "failed_or_unreachable": failed,
        "without_migrations": no_migrations, "migration_units": units,
        "by_dialect": dict(C(r["dialect"] for r in rows)),
        "by_tool": dict(C("+".join(r["tools"]) for r in rows)),
        "all": block(rows),
        "mysql_or_unknown": block([r for r in rows if r["dialect"] in ("mysql", "unknown")]),
        "mysql_only": block([r for r in rows if r["dialect"] == "mysql"]),
    }


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f} %" if b else "n/a"


def to_markdown(summary: dict) -> str:
    s = summary
    lines = [
        "# miglint: aggregate scan",
        "",
        f"- Repositories requested: {s['requested']}; analyzed: {s['analyzed']}; "
        f"unreachable: {s['failed_or_unreachable']}; without migrations: {s['without_migrations']}",
        f"- Migration units (Flyway files + Liquibase changeSets): {s['migration_units']}",
        f"- Detected dialect: {s['by_dialect']}",
        f"- Tool: {s['by_tool']}",
        "",
    ]
    for key, title in (("all", "All repositories"), ("mysql_only", "MySQL/MariaDB only"),
                       ("mysql_or_unknown", "MySQL/MariaDB or undetermined dialect")):
        b = s[key]
        lines += [f"## {title} (n = {b['repos']})", ""]
        if not b["repos"]:
            lines += ["No repositories in this group.", ""]
            continue
        lines += [
            f"- With at least one finding: {b['repos_with_any_finding']} ({_pct(b['repos_with_any_finding'], b['repos'])})",
            f"- With at least one error-level finding: {b['repos_with_any_error']} ({_pct(b['repos_with_any_error'], b['repos'])})",
            "",
            "| Rule | What | Repos affected | Findings | Per 1,000 migrations |",
            "|---|---|---|---|---|",
        ]
        for rid, (title_, _desc) in RULES.items():
            r = b["rules"][rid]
            lines.append(f"| {rid} | {title_} | {r['repos_affected']} ({_pct(r['repos_affected'], b['repos'])}) "
                         f"| {r['findings']} | {r['per_1000_units']} |")
        lines.append("")
    lines += ["_No repository names, URLs, paths or SQL are stored in this report._", ""]
    return "\n".join(lines)
