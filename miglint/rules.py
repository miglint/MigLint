"""The 5 rules. Each rule sees one Op plus the tracked schema state; nothing is probabilistic.

Engine guarantees:
  * operations on a table created in the same migration unit are never reported (table is empty);
  * `-- miglint:ignore ML00X` on a SQL statement silences that rule for the statement;
  * ML001 is skipped when the statement itself carries LOCK=NONE / ALGORITHM=INSTANT, because
    MySQL then refuses to run it rather than silently locking.
"""
from __future__ import annotations

import re
from typing import Optional

from . import model as m
from .model import Column, Finding, Op

ERROR, WARNING = "error", "warning"

RULES = {
    "ML001": ("MySQL blocking DDL",
              "ALTER that MySQL/InnoDB can only run by copying the table or without concurrent "
              "writes (type change, DROP PRIMARY KEY, CONVERT TO CHARACTER SET, FULLTEXT/SPATIAL "
              "index, stored generated or AUTO_INCREMENT column, explicit ALGORITHM=COPY / "
              "LOCK=SHARED|EXCLUSIVE)."),
    "ML002": ("Destructive change",
              "DROP TABLE, DROP COLUMN, DROP DATABASE/SCHEMA, TRUNCATE: irreversible data loss and "
              "breaks the application version still running during a rolling deploy."),
    "ML003": ("Rename of table or column",
              "Renames are not backward compatible: the previous application version fails as soon "
              "as the migration runs."),
    "ML004": ("NOT NULL without a safe path",
              "New NOT NULL column with no DEFAULT, or NOT NULL added to an existing column with "
              "no backfill."),
    "ML005": ("Unbounded data change",
              "UPDATE or DELETE with no WHERE inside a migration: one giant transaction that "
              "locks every row, bloats undo/binlog and delays replicas."),
}

_VARCHAR = re.compile(r"^VARCHAR\((\d+)\)$")
_ENUM = re.compile(r"^(ENUM|SET)\((.*)\)$")


def _enum_bytes(kind: str, members: int) -> int:
    if kind == "ENUM":
        return 1 if members <= 255 else 2
    return 1 if members <= 8 else 2 if members <= 16 else 3 if members <= 24 else 4 if members <= 32 else 8


def _family(source: str) -> str:
    return "flyway" if source == "flyway" else "liquibase"


class Schema:
    """Minimal schema state rebuilt by replaying the migrations in order."""

    def __init__(self):
        self.tables: dict = {}
        self.meta: dict = {}     # table -> {"file": where it was created, "has_pk": bool}

    def column(self, table: Optional[str], column: Optional[str]) -> Optional[Column]:
        return self.tables.get(table, {}).get(column) if table and column else None

    def apply(self, op: Op) -> None:
        t = self.tables
        if op.kind == m.CREATE_TABLE:
            t[op.table] = {c.name: c for c in op.columns}
            self.meta[op.table] = {"file": op.file, "has_pk": bool(op.detail.get("has_pk"))}
        elif op.kind == m.DROP_TABLE:
            t.pop(op.table, None)
            self.meta.pop(op.table, None)
        elif op.kind == m.RENAME_TABLE and op.table in t and op.new_name:
            t[op.new_name] = t.pop(op.table)
            if op.table in self.meta:
                self.meta[op.new_name] = self.meta.pop(op.table)
        elif op.kind == m.ADD_PRIMARY_KEY and op.table in self.meta:
            self.meta[op.table]["has_pk"] = True
        elif op.table in t:
            cols = t[op.table]
            if op.kind == m.ADD_COLUMN and op.coldef:
                cols[op.coldef.name] = op.coldef
            elif op.kind == m.DROP_COLUMN:
                cols.pop(op.column, None)
            elif op.kind == m.RENAME_COLUMN and op.column in cols and op.new_name:
                c = cols.pop(op.column)
                c.name = op.new_name
                cols[op.new_name] = c
            elif op.kind == m.MODIFY_COLUMN and op.coldef:
                cols[op.column] = op.coldef
            elif op.kind == m.CHANGE_TYPE and op.coldef and op.column in cols:
                cols[op.column].type = op.coldef.type
            elif op.kind == m.SET_NOT_NULL and op.column in cols:
                cols[op.column].nullable = False


MYSQL_ONLINE_DDL = "https://dev.mysql.com/doc/refman/8.0/en/innodb-online-ddl-operations.html"
DOCS = {"ML001": MYSQL_ONLINE_DDL}


def _f(op: Op, rule: str, severity: str, message: str, hint: str) -> Finding:
    return Finding(rule, severity, op.file, op.line, op.table, message, hint, op.source,
                   DOCS.get(rule, ""))


_OSC_HINT = ("Run it with an online schema change tool (gh-ost, pt-online-schema-change) or in a "
             "maintenance window; or add `ALGORITHM=INPLACE, LOCK=NONE` so MySQL fails fast "
             "instead of locking.")
_EXPAND_HINT = ("Use expand/contract: ship the code that no longer depends on it first, and run "
                "the destructive step in a later release.")


def _type_change(op: Op, old: Optional[Column]) -> list:
    new = op.coldef.type if op.coldef else None
    col = f"`{op.table}.{op.column}`"
    if not new:
        return []
    if old is None or not old.type:
        if op.kind == m.CHANGE_TYPE:
            return [_f(op, "ML001", WARNING,
                       f"Data type of {col} changes to {new}; previous type not found in the scanned "
                       "migrations. On MySQL a type change is ALGORITHM=COPY only: the table is "
                       "rebuilt and writes are blocked meanwhile.", _OSC_HINT)]
        return [_f(op, "ML001", WARNING,
                   f"MODIFY/CHANGE redefines {col} as {new}; previous definition not found in the "
                   "scanned migrations. If the data type differs, MySQL copies the table and blocks "
                   "writes.", _OSC_HINT)]
    if old.type == new:
        return []
    eo, en = _ENUM.match(old.type), _ENUM.match(new)
    if eo and en and eo.group(1) == en.group(1):
        # Appending members to an ENUM/SET is instant or in-place as long as the storage size
        # stays the same (MySQL Online DDL, "Modifying the definition of an ENUM or SET column").
        a, b = eo.group(2).split(","), en.group(2).split(",")
        if b[:len(a)] == a and _enum_bytes(eo.group(1), len(a)) == _enum_bytes(en.group(1), len(b)):
            return []
    mo, mn = _VARCHAR.match(old.type), _VARCHAR.match(new)
    if mo and mn:
        o, n = int(mo.group(1)), int(mn.group(1))
        if n < o:
            return [_f(op, "ML001", ERROR,
                       f"{col} shrinks from {old.type} to {new}. Decreasing VARCHAR size requires "
                       "ALGORITHM=COPY (table rebuilt, writes blocked) and can truncate data.",
                       _OSC_HINT)]
        if n <= 63 or o >= 256:
            return []   # same number of length bytes under any charset: in-place, metadata only
        return [_f(op, "ML001", WARNING,
                   f"{col} grows from {old.type} to {new}. It is in-place only if the column stays "
                   "on the same side of the 255-byte boundary (with utf8mb4 that is 63 characters); "
                   "otherwise MySQL copies the table and blocks writes.", _OSC_HINT)]
    return [_f(op, "ML001", ERROR,
               f"Data type of {col} changes from {old.type} to {new}. On MySQL this is only "
               "supported with ALGORITHM=COPY: the table is rebuilt and writes are blocked for the "
               "whole copy.", _OSC_HINT)]


def rule_ml001(op: Op, schema: Schema, kinds_in_stmt: set) -> list:
    if op.online_guard:
        return []
    k = op.kind
    tbl = f"`{op.table}`"
    if k in (m.MODIFY_COLUMN, m.CHANGE_TYPE):
        return _type_change(op, schema.column(op.table, op.column))
    if k == m.DROP_PRIMARY_KEY:
        if m.ADD_PRIMARY_KEY in kinds_in_stmt:
            return [_f(op, "ML001", WARNING,
                       f"Primary key of {tbl} is replaced: in-place but the whole table is rebuilt "
                       "(expensive on large tables).", _OSC_HINT)]
        return [_f(op, "ML001", ERROR,
                   f"DROP PRIMARY KEY on {tbl} without adding a new one in the same statement is "
                   "ALGORITHM=COPY only: table rebuilt, writes blocked.", _OSC_HINT)]
    if k == m.ADD_PRIMARY_KEY and m.DROP_PRIMARY_KEY not in kinds_in_stmt:
        meta = schema.meta.get(op.table)
        if meta and meta["file"] == op.file and not meta["has_pk"]:
            # Generated baselines (Liquibase generateChangeLog, dumps) create the table without a
            # key and add it right after, in the same file: the table is still empty.
            return []
        return [_f(op, "ML001", WARNING,
                   f"ADD PRIMARY KEY on {tbl} rebuilds the whole table (in-place, but expensive) and "
                   "fails if the key columns contain NULL or duplicates.", _OSC_HINT)]
    if k == m.CONVERT_CHARSET:
        return [_f(op, "ML001", ERROR,
                   f"CONVERT TO CHARACTER SET on {tbl} rebuilds the table and does not permit "
                   "concurrent writes.", _OSC_HINT)]
    if k == m.ADD_INDEX and op.detail.get("index_kind") in ("fulltext", "spatial"):
        kind = op.detail["index_kind"].upper()
        return [_f(op, "ML001", ERROR,
                   f"Adding a {kind} index on {tbl} does not permit concurrent writes"
                   + (" (and the first FULLTEXT index rebuilds the table)." if kind == "FULLTEXT" else "."),
                   _OSC_HINT)]
    if k == m.ALTER_OPTION:
        algo, lock = op.detail.get("algorithm"), op.detail.get("lock")
        if algo == "COPY" or lock in ("SHARED", "EXCLUSIVE"):
            what = f"ALGORITHM={algo}" if algo == "COPY" else f"LOCK={lock}"
            return [_f(op, "ML001", ERROR,
                       f"ALTER on {tbl} explicitly requests {what}: writes are blocked while it runs.",
                       _OSC_HINT)]
    if k == m.ADD_COLUMN and op.coldef is not None:
        if op.coldef.generated == "stored":
            return [_f(op, "ML001", ERROR,
                       f"Adding STORED generated column `{op.table}.{op.column}` is ALGORITHM=COPY "
                       "only: table rebuilt, writes blocked.", _OSC_HINT)]
        if op.coldef.auto_increment:
            return [_f(op, "ML001", ERROR,
                       f"Adding AUTO_INCREMENT column `{op.table}.{op.column}` rebuilds the table "
                       "and does not permit concurrent writes.", _OSC_HINT)]
    return []


def rule_ml002(op: Op, schema: Schema, kinds_in_stmt: set) -> list:
    k = op.kind
    if k == m.DROP_TABLE:
        return [_f(op, "ML002", WARNING, f"DROP TABLE `{op.table}`: data is lost and any running "
                   "instance still using the table fails.", _EXPAND_HINT)]
    if k == m.DROP_COLUMN:
        return [_f(op, "ML002", WARNING, f"DROP COLUMN `{op.table}.{op.column}`: data is lost and the "
                   "previous application version (still running during the deploy) fails on every "
                   "query that names the column.", _EXPAND_HINT)]
    if k == m.DROP_DATABASE:
        return [_f(op, "ML002", WARNING, f"DROP DATABASE/SCHEMA `{op.table}` inside a migration.",
                   "Never drop a schema from an automated migration.")]
    if k == m.TRUNCATE:
        return [_f(op, "ML002", WARNING, f"TRUNCATE `{op.table}`: all rows are deleted and it cannot "
                   "be rolled back (implicit commit on MySQL).", _EXPAND_HINT)]
    return []


def rule_ml003(op: Op, schema: Schema, kinds_in_stmt: set) -> list:
    hint = ("Add the new name, write to both, backfill, switch reads, then drop the old one in a "
            "later release (expand/contract).")
    if op.kind == m.RENAME_TABLE:
        return [_f(op, "ML003", WARNING, f"Table `{op.table}` is renamed to `{op.new_name}`: the "
                   "application version still running stops finding it immediately.", hint)]
    if op.kind == m.RENAME_COLUMN:
        if (op.column or "").lower() == (op.new_name or "").lower():
            return []       # case-only "rename": MySQL column names are case-insensitive
        return [_f(op, "ML003", WARNING, f"Column `{op.table}.{op.column}` is renamed to "
                   f"`{op.new_name}`: the application version still running fails on every query "
                   "that names the old column.", hint)]
    return []


def rule_ml004(op: Op, schema: Schema, kinds_in_stmt: set) -> list:
    k = op.kind
    c = op.coldef
    if k == m.ADD_COLUMN and c is not None:
        if c.nullable is False and not c.has_default and not c.auto_increment and not c.generated:
            return [_f(op, "ML004", WARNING,
                       f"New column `{op.table}.{op.column}` is NOT NULL with no DEFAULT: INSERTs "
                       "from the application version still running fail in strict SQL mode (and on "
                       "PostgreSQL the ALTER itself fails if the table has rows).",
                       "Add it nullable or with a DEFAULT, backfill, then tighten to NOT NULL in a "
                       "later migration.")]
        return []
    becomes_not_null = (k == m.MODIFY_COLUMN and c is not None and c.nullable is False) or \
                       (k == m.SET_NOT_NULL and not op.detail.get("backfill"))
    if not becomes_not_null:
        return []
    old = schema.column(op.table, op.column)
    if old is not None and old.nullable is False:
        return []
    known = old is not None
    msg = (f"Column `{op.table}.{op.column}` becomes NOT NULL" +
           (" (it currently allows NULL)" if known else
            " (previous definition not found; applies if it currently allows NULL)") +
           ": the migration fails if any row holds NULL, and MySQL rebuilds the whole table.")
    return [_f(op, "ML004", WARNING, msg,
               "Backfill NULLs in a previous migration (in batches) and make sure no running "
               "code still writes NULL.")]


def rule_ml005(op: Op, schema: Schema, kinds_in_stmt: set) -> list:
    if op.kind in (m.UPDATE, m.DELETE) and not op.detail.get("has_where"):
        verb = "UPDATE" if op.kind == m.UPDATE else "DELETE"
        sev = WARNING
        return [_f(op, "ML005", sev,
                   f"{verb} on `{op.table}` has no WHERE: every row is locked in one transaction "
                   "(undo/binlog growth, replica lag" +
                   (", and the data is gone)." if op.kind == m.DELETE else ")."),
                   "Do the data change in bounded batches outside the schema migration, or add an "
                   "explicit WHERE.")]
    return []


_ALL = (("ML001", rule_ml001), ("ML002", rule_ml002), ("ML003", rule_ml003),
        ("ML004", rule_ml004), ("ML005", rule_ml005))


LARGE, SMALL = "large", "small"


def apply_config(findings: list, config: dict) -> list:
    """Table size hints and per-rule severity overrides from .miglint.yml.

    tables: {orders: large, country: small}
      small -> lock and bulk-write findings (ML001, ML005) are dropped: they do not matter there.
      large -> ML001, ML004 and ML005 findings become errors.
    rules: {ML002: error | warning | off}
    Size never changes ML002/ML003: breaking the running version does not depend on row count.
    """
    tables = {str(k).lower(): str(v).lower() for k, v in (config.get("tables") or {}).items()}
    rules = {str(k).upper(): str(v).lower() for k, v in (config.get("rules") or {}).items()}
    out = []
    for f in findings:
        override = rules.get(f.rule)
        if override == "off":
            continue
        size = tables.get((f.table or "").lower())
        if size == SMALL and f.rule in ("ML001", "ML005"):
            continue
        if override in (ERROR, WARNING):
            f.severity = override
        if size == LARGE and f.rule in ("ML001", "ML004", "ML005"):
            f.severity = ERROR
        out.append(f)
    return out


def evaluate(ops: list, dialect: str, suppressed: list = None) -> list:
    """Run every rule over ops (already in execution order). dialect: mysql|postgres|other|unknown.
    Findings silenced by a valid `miglint:ignore` are appended to `suppressed` with their reason."""
    if suppressed is None:
        suppressed = []
    bad_ignore_seen: set = set()
    mysql_rules = dialect in ("mysql", "unknown")
    kinds_by_stmt: dict = {}
    for op in ops:
        kinds_by_stmt.setdefault(op.statement, set()).add(op.kind)
    created_in_unit: dict = {}
    for op in ops:
        if op.kind == m.CREATE_TABLE:
            created_in_unit.setdefault(op.unit, set()).add(op.table)
    schemas: dict = {}
    fresh: dict = {}
    findings: list = []
    for op in ops:
        schema = schemas.setdefault(_family(op.source), Schema())
        fresh_tables = fresh.setdefault(op.unit, set())
        if op.kind == m.CREATE_TABLE:
            fresh_tables.add(op.table)
        elif op.kind == m.DROP_TABLE and op.table in created_in_unit.get(op.unit, ()):
            pass    # "DROP TABLE IF EXISTS x; CREATE TABLE x": recreate pattern of baselines and dumps
        elif op.table in fresh_tables:
            if op.kind == m.RENAME_TABLE and op.new_name:
                fresh_tables.add(op.new_name)
        else:
            for rid, fn in _ALL:
                if rid == "ML001" and not mysql_rules:
                    continue
                got = fn(op, schema, kinds_by_stmt[op.statement])
                if rid in op.ignores:
                    suppressed.extend({**f.as_dict(), "reason": op.ignores[rid]} for f in got)
                else:
                    findings.extend(got)
        if op.ignore_invalid and op.statement not in bad_ignore_seen:
            bad_ignore_seen.add(op.statement)
            findings.append(_f(op, "ML900", WARNING,
                               "Malformed miglint:ignore: it silences nothing.",
                               "Write it as `miglint:ignore ML002: <reason>` (rule id and reason are "
                               "both mandatory)."))
        schema.apply(op)
    return findings
