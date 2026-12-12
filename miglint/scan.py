"""Discovery of migration files under a directory and orchestration of one scan."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from . import liquibase
from .rules import apply_config, evaluate
from .sqlfront import Counter, parse_sql

MAX_FILE_BYTES = 2_000_000
SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "out", ".gradle", ".idea",
             ".mvn", "vendor", "venv", ".venv", "__pycache__",
             "test", "tests", "testdata", "fixtures", "it", "integration-test"}   # not production migrations

_FLYWAY = re.compile(r"^(V|R|U|B)([0-9][0-9._]*)?__.+\.sql$")
_FLYWAY_VERSION = re.compile(r"^[VB]([0-9][0-9._]*)__")
_MYSQL_SIGNS = re.compile(r"ENGINE\s*=|AUTO_INCREMENT|`|\bUNSIGNED\b|utf8mb4|dbms\s*[:=]\s*[\"']?[^\"'\n]*(mysql|mariadb)",
                          re.IGNORECASE)
_PG_SIGNS = re.compile(r"\b(BIG)?SERIAL\b|CONCURRENTLY|::|plpgsql|\bJSONB\b|TIMESTAMPTZ|"
                       r"dbms\s*[:=]\s*[\"']?[^\"'\n]*postgres", re.IGNORECASE)
_OTHER_SIGNS = re.compile(r"\bVARCHAR2\b|\bNVARCHAR\b|\bIDENTITY\s*\(|\bNUMBER\s*\(|^\s*GO\s*$",
                          re.IGNORECASE | re.MULTILINE)


@dataclass
class ScanResult:
    root: str
    dialect: str = "unknown"
    files: dict = field(default_factory=dict)         # source -> number of files
    units: int = 0                                    # Flyway files + Liquibase changeSets
    ops: int = 0
    findings: list = field(default_factory=list)
    skipped: list = field(default_factory=list)       # (file, reason)
    suppressed: list = field(default_factory=list)    # findings silenced by miglint:ignore, with reason
    locations: list = field(default_factory=list)     # dialect of each Flyway location / Liquibase set


_FLAVOURS = ("mysql", "mariadb", "postgresql", "postgres", "pgsql", "h2", "hsqldb", "hsql", "sqlite",
             "oracle", "sqlserver", "mssql", "db2", "derby", "cockroachdb", "snowflake")
_FLAVOUR_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(_FLAVOURS) + r")(?![a-z])", re.IGNORECASE)


def _flavour(rel: str) -> str:
    """Database flavour named in the directory path of a Flyway file, or "default"."""
    found = _FLAVOUR_RE.findall(os.path.dirname(rel).replace("\\", "/"))
    return found[-1].lower() if found else "default"


def _version_key(name: str):
    mt = _FLYWAY_VERSION.match(name)
    if not mt:
        return (1, (), name)                          # repeatable migrations run last
    parts = tuple(int(x) for x in re.split(r"[._]", mt.group(1)) if x.isdigit())
    return (0, parts, name)


def _sniff(path: str, name: str, head: str, all_sql: bool):
    low = name.lower()
    if low.endswith(".sql"):
        if re.search(r"^\s*--\s*liquibase formatted sql", head, re.IGNORECASE):
            return "liquibase-sql"
        if _FLYWAY.match(name):
            return None if name.startswith("U") else "flyway"   # undo scripts drop things by design
        return "flyway" if all_sql else None
    if low.endswith(".xml") and "<databaseChangeLog" in head:
        return "liquibase-xml"
    if low.endswith((".yml", ".yaml")) and re.search(r"^databaseChangeLog\s*:", head, re.MULTILINE):
        return "liquibase-yaml"
    if low.endswith(".json") and '"databaseChangeLog"' in head:
        return "liquibase-json"
    return None


def discover(root: str, all_sql: bool = False) -> list:
    """Returns [(relative_path, source)]. Never follows symlinks, never leaves root."""
    found = []
    if os.path.isfile(root):
        with open(root, "rb") as fh:
            head = fh.read(4096).decode("utf-8", errors="replace")
        src = _sniff(root, os.path.basename(root), head, True)
        return [(os.path.basename(root), src)] if src else []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            if not name.lower().endswith((".sql", ".xml", ".yml", ".yaml", ".json")):
                continue
            full = os.path.join(dirpath, name)
            try:
                if os.path.islink(full) or not os.path.isfile(full) or os.path.getsize(full) > MAX_FILE_BYTES:
                    continue
                with open(full, "rb") as fh:
                    head = fh.read(4096).decode("utf-8", errors="replace")
            except OSError:
                continue
            src = _sniff(full, name, head, all_sql)
            if src:
                found.append((os.path.relpath(full, root), src))
    return found


def detect_dialect(texts: list, paths: list) -> str:
    my = pg = other = 0
    for t in texts:
        my += len(_MYSQL_SIGNS.findall(t))
        pg += len(_PG_SIGNS.findall(t))
        other += len(_OTHER_SIGNS.findall(t))
    joined = " ".join(paths).lower()
    my += 5 * len(re.findall(r"mysql|mariadb", joined))
    pg += 5 * len(re.findall(r"postgres|/pg/", joined))
    best = max(my, pg, other)
    if best == 0:
        return "unknown"
    if my == best and my > pg and my > other:
        return "mysql"
    if pg == best and pg > my and pg > other:
        return "postgres"
    if other == best and other > my and other > pg:
        return "other"
    return "unknown"


def _liquibase_dialect(texts: list) -> str:
    """mysql if anything in the changelogs targets MySQL; postgres only if nothing does."""
    my = sum(len(_MYSQL_SIGNS.findall(t)) + len(re.findall(r"mysql|mariadb", t, re.IGNORECASE)) for t in texts)
    pg = sum(len(_PG_SIGNS.findall(t)) for t in texts)
    if my:
        return "mysql"
    return "postgres" if pg else "unknown"


def changed_lines(root: str, base_ref: str) -> dict:
    """{relative_path: set(added line numbers)} between base_ref and the working tree."""
    import subprocess
    top = root if os.path.isdir(root) else os.path.dirname(root) or "."
    out = subprocess.run(["git", "-C", top, "diff", "--relative", "--unified=0", "--no-color",
                          "--no-ext-diff", base_ref, "--", "."],
                         check=True, capture_output=True, text=True).stdout
    added: dict = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and cur:
            mt = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if mt:
                start, count = int(mt.group(1)), int(mt.group(2) or 1)
                added.setdefault(cur, set()).update(range(start, start + count))
    return added


CONFIG_NAMES = (".miglint.yml", ".miglint.yaml")


def load_config(root: str, path: str = None) -> dict:
    """Reads .miglint.yml from the scanned directory (or an explicit path). {} if there is none."""
    if path is None:
        base = root if os.path.isdir(root) else os.path.dirname(root) or "."
        for name in CONFIG_NAMES:
            cand = os.path.join(base, name)
            if os.path.isfile(cand):
                path = cand
                break
    if path is None:
        return {}
    if liquibase.yaml is None:
        raise SystemExit("miglint: reading .miglint.yml needs PyYAML (pip install pyyaml)")
    with open(path, "r", encoding="utf-8") as fh:
        doc = liquibase.yaml.safe_load(fh) or {}
    if not isinstance(doc, dict):
        raise SystemExit(f"miglint: {path} must be a mapping")
    for key in ("tables", "rules"):
        if doc.get(key) is not None and not isinstance(doc[key], dict):
            raise SystemExit(f"miglint: `{key}` in {path} must be a mapping")
    for t, v in (doc.get("tables") or {}).items():
        if str(v).lower() not in ("small", "large"):
            raise SystemExit(f"miglint: table hint for `{t}` must be small or large")
    for r, v in (doc.get("rules") or {}).items():
        if str(v).lower() not in ("error", "warning", "off"):
            raise SystemExit(f"miglint: rule setting for `{r}` must be error, warning or off")
    return doc


def scan(root: str, dialect: str = "auto", all_sql: bool = False, config: dict = None) -> ScanResult:
    res = ScanResult(root=root)
    files = discover(root, all_sql)
    base = os.path.dirname(root) if os.path.isfile(root) else root
    contents: dict = {}
    for rel, _src in files:
        with open(os.path.join(base, rel), "rb") as fh:
            contents[rel] = fh.read()
    texts = {rel: data.decode("utf-8", errors="replace") for rel, data in contents.items()}
    res.dialect = detect_dialect(list(texts.values()), list(texts)) if dialect == "auto" else dialect
    # Liquibase changelogs are usually database-agnostic and often multi-database: in auto mode we
    # always read them as MySQL would (changeSets restricted to another dbms are dropped).
    targets = {"postgresql", "postgres"} if dialect == "postgres" else set(liquibase.MYSQL_DBMS)

    counter = Counter()
    lq_ops: list = []
    flyway = sorted((f for f in files if f[1] == "flyway"),
                    key=lambda f: _version_key(os.path.basename(f[0])))
    others = sorted(f for f in files if f[1] != "flyway")
    extra_sql: set = set()

    # Flyway: one "location" per database flavour found in the path (db/migration/mysql,
    # db/migration/postgresql...). Each location has its own dialect and its own schema state.
    groups: dict = {}
    for rel, src in flyway:
        groups.setdefault(_flavour(rel), []).append(rel)
    for flavour, rels in sorted(groups.items()):
        if dialect != "auto":
            g_dialect = dialect
        elif flavour == "default":
            g_dialect = detect_dialect([texts[r] for r in rels], rels)
        else:
            g_dialect = "mysql" if flavour in ("mysql", "mariadb") else \
                        "postgres" if flavour.startswith("postgres") else "other"
        g_ops: list = []
        for rel in rels:
            g_ops.extend(parse_sql(texts[rel], rel, "flyway", rel, counter))
            res.files["flyway"] = res.files.get("flyway", 0) + 1
            res.units += 1
        res.ops += len(g_ops)
        res.findings.extend(evaluate(g_ops, g_dialect, res.suppressed))
        res.locations.append(g_dialect)

    for rel, src in others:
        try:
            if src == "liquibase-sql":
                new, units = liquibase.parse_formatted_sql(texts[rel], rel, counter, targets)
            else:
                new, units = liquibase.parse_changelog(
                    contents[rel], rel, src, counter, targets,
                    root=None if os.path.isfile(root) else root,
                    abspath=os.path.join(base, rel), extra_sql=extra_sql)
        except liquibase.ChangelogError as e:
            res.skipped.append((rel, str(e)))
            continue
        except RecursionError:
            res.skipped.append((rel, "too deeply nested"))
            continue
        res.files[src] = res.files.get(src, 0) + 1
        res.units += units
        lq_ops.extend(new)
    if lq_ops:
        lq_texts = [texts[r] for r, _s in others]
        lq_dialect = dialect if dialect != "auto" else _liquibase_dialect(lq_texts)
        res.ops += len(lq_ops)
        res.findings.extend(evaluate(lq_ops, lq_dialect, res.suppressed))
        res.locations.append(lq_dialect)
    if dialect == "auto" and res.locations:
        # Repository-level label: MySQL wins if any location targets it.
        for cand in ("mysql", "unknown", "postgres", "other"):
            if cand in res.locations:
                res.dialect = cand
                break
    if config:
        res.findings = apply_config(res.findings, config)
    res.findings.sort(key=lambda f: (f.file, f.line, f.rule))
    return res
