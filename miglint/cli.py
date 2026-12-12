"""Command line entry point: `python -m miglint ...`."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, aggregate
from .rules import DOCS, RULES
from .scan import changed_lines, load_config, scan


def _text(res, out) -> None:
    for f in res.findings:
        print(f"{f.file}:{f.line}: {f.severity} {f.rule} {f.message}", file=out)
        print(f"    fix: {f.hint}", file=out)
        if f.doc:
            print(f"    doc: {f.doc}", file=out)
    errors = sum(1 for f in res.findings if f.severity == "error")
    warnings = len(res.findings) - errors
    files = ", ".join(f"{n} {s}" for s, n in sorted(res.files.items())) or "no migration files"
    print(f"\nmiglint {__version__}: {files}; {res.units} migration units; dialect {res.dialect}; "
          f"{errors} error(s), {warnings} warning(s)", file=out)
    if res.dialect not in ("mysql", "unknown"):
        print("note: ML001 (MySQL blocking DDL) was skipped because the detected dialect is not "
              "MySQL/MariaDB. Force it with --dialect mysql.", file=out)
    for s in res.suppressed:
        print(f"ignored {s['file']}:{s['line']} {s['rule']} (reason: {s['reason']})", file=out)
    for file, reason in res.skipped:
        print(f"skipped {file}: {reason}", file=out)


def _github(res, out) -> None:
    for f in res.findings:
        msg = f"{f.message} Fix: {f.hint}".replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::{f.severity} file={f.file},line={f.line},title={f.rule}::{msg}", file=out)


def _sarif(res, out) -> None:
    rules = [{"id": rid, "name": title.replace(" ", ""), "shortDescription": {"text": title},
              "fullDescription": {"text": desc}, **({"helpUri": DOCS[rid]} if rid in DOCS else {})}
             for rid, (title, desc) in RULES.items()]
    results = [{"ruleId": f.rule, "level": f.severity,
                "message": {"text": f"{f.message} Fix: {f.hint}"},
                "locations": [{"physicalLocation": {
                    "artifactLocation": {"uri": f.file.replace("\\", "/")},
                    "region": {"startLine": max(1, f.line)}}}]} for f in res.findings]
    json.dump({"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
               "runs": [{"tool": {"driver": {"name": "miglint", "version": __version__,
                                             "rules": rules}}, "results": results}]}, out, indent=2)
    print(file=out)


def cmd_scan(args) -> int:
    config = {} if args.no_config else load_config(args.path, args.config)
    res = scan(args.path, args.dialect, args.all_sql, config)
    if args.diff_base:
        # History is still replayed to rebuild the schema; only findings on added lines are kept.
        added = changed_lines(args.path, args.diff_base)
        res.findings = [f for f in res.findings if f.line in added.get(f.file.replace("\\", "/"), ())]
        res.suppressed = [s for s in res.suppressed if s["line"] in added.get(s["file"].replace("\\", "/"), ())]
    if args.format in ("sarif", "github"):
        # CI tools expect paths relative to the working directory (the repository root), not to the
        # scanned folder.
        base = args.path if os.path.isdir(args.path) else os.path.dirname(args.path)
        prefix = os.path.relpath(base or ".", os.getcwd())
        if prefix not in (".", ""):
            for f in res.findings:
                f.file = os.path.join(prefix, f.file).replace("\\", "/")
    if args.format == "sarif":
        _sarif(res, sys.stdout)
    elif args.format == "json":
        json.dump({"dialect": res.dialect, "files": res.files, "migration_units": res.units,
                   "findings": [f.as_dict() for f in res.findings],
                   "suppressed": res.suppressed,
                   "skipped": [{"file": a, "reason": b} for a, b in res.skipped]},
                  sys.stdout, indent=2)
        print()
    elif args.format == "github":
        _github(res, sys.stdout)
    else:
        _text(res, sys.stdout)
    if args.fail_on == "never":
        return 0
    bad = [f for f in res.findings if args.fail_on == "warning" or f.severity == "error"]
    return 1 if bad else 0


def cmd_aggregate(args) -> int:
    targets = list(args.targets)
    if args.targets_file:
        with open(args.targets_file, "r", encoding="utf-8") as fh:
            targets += [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
    if not targets:
        print("no targets given", file=sys.stderr)
        return 2
    result = aggregate.run(targets, args.dialect, args.max_repos, args.min_migrations, args.delay,
                           log=lambda s: print(s, file=sys.stderr))
    md = aggregate.to_markdown(result["summary"])
    if args.out_json:
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(result["summary"], fh, indent=2)
    if args.out_md:
        with open(args.out_md, "w", encoding="utf-8") as fh:
            fh.write(md)
    if args.per_repo_out:
        with open(args.per_repo_out, "w", encoding="utf-8") as fh:
            for row in result["rows"]:
                fh.write(json.dumps(row) + "\n")
    print(md)
    return 0


def cmd_rules(_args) -> int:
    for rid, (title, desc) in RULES.items():
        print(f"{rid}  {title}\n       {desc}\n")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="miglint", description="Deterministic safety linter for "
                                 "Flyway and Liquibase (XML/YAML/JSON/SQL) migrations.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="lint the migrations under a directory (or one file)")
    sp.add_argument("path")
    sp.add_argument("--dialect", choices=["auto", "mysql", "postgres", "other"], default="auto")
    sp.add_argument("--format", choices=["text", "json", "github", "sarif"], default="text")
    sp.add_argument("--diff-base", metavar="GIT_REF",
                    help="report only findings on lines added since this git ref (pull request mode)")
    sp.add_argument("--fail-on", choices=["error", "warning", "never"], default="error")
    sp.add_argument("--config", help="path to a .miglint.yml (default: the one in the scanned directory)")
    sp.add_argument("--no-config", action="store_true", help="ignore any .miglint.yml")
    sp.add_argument("--all-sql", action="store_true",
                    help="treat every .sql file as a migration, not only Flyway-named ones")
    sp.set_defaults(fn=cmd_scan)

    ag = sub.add_parser("aggregate", help="anonymous aggregate statistics over many repositories")
    ag.add_argument("targets", nargs="*", help="local directories or https:// git URLs")
    ag.add_argument("--targets-file", help="file with one target per line")
    ag.add_argument("--dialect", choices=["auto", "mysql", "postgres", "other"], default="auto")
    ag.add_argument("--max-repos", type=int, default=50)
    ag.add_argument("--min-migrations", type=int, default=1)
    ag.add_argument("--delay", type=float, default=1.0, help="seconds between clones")
    ag.add_argument("--out-json")
    ag.add_argument("--out-md")
    ag.add_argument("--per-repo-out", help="JSONL with one anonymous, shuffled row per repository")
    ag.set_defaults(fn=cmd_aggregate)

    ru = sub.add_parser("rules", help="list the rules")
    ru.set_defaults(fn=cmd_rules)

    args = ap.parse_args(argv)
    return args.fn(args)
