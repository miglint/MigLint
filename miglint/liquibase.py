"""Liquibase frontend: XML, YAML, JSON and formatted-SQL changelogs -> model.Op.

XML and YAML/JSON are first normalised to the same tiny `Change` shape, so the mapping
from Liquibase change types to operations is written once.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional
from xml.parsers import expat

from . import model as m
from .model import Column
from .sqlfront import Counter, normalize_type, parse_ignore, parse_sql

try:  # PyYAML is only needed for YAML changelogs
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

MYSQL_DBMS = {"mysql", "mariadb"}
_DEFAULT_KEYS = ("defaultValue", "defaultValueNumeric", "defaultValueBoolean", "defaultValueDate",
                 "defaultValueComputed", "defaultValueSequenceNext", "defaultValueConstraintName")


class ChangelogError(Exception):
    pass


@dataclass
class Change:
    name: str
    attrs: dict
    columns: list = field(default_factory=list)   # list of dict (with optional "constraints" dict)
    has_where: bool = False
    sql: Optional[str] = None
    line: int = 1


@dataclass
class ChangeSet:
    id: str
    dbms: Optional[str]
    changes: list
    line: int = 1
    context: Optional[str] = None
    comment: str = ""                    # <comment> text: may carry `miglint:ignore ML00X: reason`


def dbms_applies(dbms: Optional[str], targets: set) -> bool:
    """Liquibase `dbms` attribute semantics: comma list, `!name` excludes."""
    if not dbms:
        return True
    items = [x.strip().lower() for x in str(dbms).split(",") if x.strip()]
    if not items or "all" in items:
        return True
    pos = {x for x in items if not x.startswith("!")}
    neg = {x[1:] for x in items if x.startswith("!")}
    if targets & neg:
        return False
    return bool(pos & targets) if pos else True


_DB_NAMES = {"mysql", "mariadb", "postgresql", "postgres", "oracle", "mssql", "sqlserver", "h2",
             "hsqldb", "sqlite", "db2", "derby"}


def context_applies(context, targets: set) -> bool:
    """Some projects use `context` as a database selector (context="postgresql").
    Only that case is interpreted; any other context is left alone."""
    if not context:
        return True
    names = {x.strip().lower() for x in re.split(r"[,\s]+|\bor\b", str(context)) if x.strip()}
    dbs = names & _DB_NAMES
    if not dbs or dbs != names:
        return True
    return bool(dbs & targets)


def _is_false(v) -> bool:
    return str(v).strip().lower() == "false"


def _is_true(v) -> bool:
    return str(v).strip().lower() == "true"


# ---------------------------------------------------------------- XML

@dataclass
class _Node:
    tag: str
    attrs: dict
    line: int
    children: list = field(default_factory=list)
    text: str = ""


def _parse_xml(data: bytes) -> _Node:
    parser = expat.ParserCreate()
    parser.buffer_text = True
    stack: list = []
    root: list = []

    def start(name, attrs):
        node = _Node(name.split(":")[-1], dict(attrs), parser.CurrentLineNumber)
        if stack:
            stack[-1].children.append(node)
        else:
            root.append(node)
        stack.append(node)

    def end(_name):
        stack.pop()

    def chars(data_):
        if stack:
            stack[-1].text += data_

    def forbid(*_a):
        # Untrusted input: refuse DTD entity declarations (entity-expansion bombs, XXE).
        raise ChangelogError("XML entity declarations are not allowed")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.EntityDeclHandler = forbid
    parser.UnparsedEntityDeclHandler = forbid
    parser.ExternalEntityRefHandler = forbid
    try:
        parser.Parse(data, True)
    except expat.ExpatError as e:
        raise ChangelogError(f"invalid XML: {e}") from e
    if not root:
        raise ChangelogError("empty XML")
    return root[0]


_NON_CHANGE_TAGS = {"rollback", "preConditions", "comment", "validCheckSum", "modifySql",
                    "property", "include", "includeAll"}


def _xml_changesets(data: bytes) -> list:
    root = _parse_xml(data)
    if root.tag != "databaseChangeLog":
        raise ChangelogError("not a Liquibase changelog")
    out = []
    for cs in root.children:
        if cs.tag != "changeSet":
            continue
        changes = []
        for ch in cs.children:
            if ch.tag in _NON_CHANGE_TAGS:
                continue
            cols = []
            has_where = False
            for sub in ch.children:
                if sub.tag == "column":
                    d = dict(sub.attrs)
                    for c2 in sub.children:
                        if c2.tag == "constraints":
                            d["constraints"] = dict(c2.attrs)
                    cols.append(d)
                elif sub.tag == "where" and sub.text.strip():
                    has_where = True
            if ch.attrs.get("where", "").strip():
                has_where = True
            changes.append(Change(ch.tag, dict(ch.attrs), cols, has_where,
                                  ch.text if ch.tag == "sql" else None, ch.line))
        dbms = cs.attrs.get("dbms") or _xml_precondition_dbms(cs)
        comment = " ".join(ch.text for ch in cs.children if ch.tag == "comment")
        out.append(ChangeSet(str(cs.attrs.get("id", "?")), dbms, changes, cs.line,
                             cs.attrs.get("context") or cs.attrs.get("contextFilter"), comment))
    return out


def _xml_precondition_dbms(cs: _Node) -> Optional[str]:
    """`<preConditions><dbms type="postgresql"/></preConditions>` restricts the changeSet too."""
    types: list = []

    def walk(node: _Node):
        for ch in node.children:
            if ch.tag == "dbms" and ch.attrs.get("type"):
                types.append(ch.attrs["type"])
            elif ch.tag in ("and", "or"):
                walk(ch)          # never descend into <not>

    for ch in cs.children:
        if ch.tag == "preConditions":
            walk(ch)
    return ",".join(types) or None


def _tree_precondition_dbms(pre) -> Optional[str]:
    types: list = []

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            for k, v in node.items():
                if k == "dbms" and isinstance(v, dict) and v.get("type"):
                    types.append(str(v["type"]))
                elif k in ("and", "or"):
                    walk(v)

    walk(pre)
    return ",".join(types) or None


# ---------------------------------------------------------------- YAML / JSON

_LINE = "__line__"

if yaml is not None:
    class _LineLoader(yaml.SafeLoader):
        pass

    def _map_with_line(loader, node):
        loader.flatten_mapping(node)
        mapping = loader.construct_mapping(node, deep=True)
        mapping[_LINE] = node.start_mark.line + 1
        return mapping

    _LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _map_with_line)


def _single_key(d: dict):
    for k, v in d.items():
        if k != _LINE:
            return k, v
    return None, None


def _tree_changesets(doc) -> list:
    """Shared by YAML and JSON: both deserialize to the same structure."""
    if not isinstance(doc, dict) or not isinstance(doc.get("databaseChangeLog"), list):
        raise ChangelogError("not a Liquibase changelog")
    out = []
    for item in doc["databaseChangeLog"]:
        if not isinstance(item, dict) or not isinstance(item.get("changeSet"), dict):
            continue
        cs = item["changeSet"]
        changes = []
        for ch in cs.get("changes") or []:
            if not isinstance(ch, dict):
                continue
            name, body = _single_key(ch)
            if name is None:
                continue
            line = ch.get(_LINE, cs.get(_LINE, 1))
            if isinstance(body, str):
                changes.append(Change(name, {}, [], False, body if name == "sql" else None, line))
                continue
            if not isinstance(body, dict):
                continue
            cols = []
            for c in body.get("columns") or []:
                if isinstance(c, dict) and isinstance(c.get("column"), dict):
                    cols.append({k: v for k, v in c["column"].items() if k != _LINE})
            attrs = {k: v for k, v in body.items()
                     if k != _LINE and not isinstance(v, (dict, list))}
            has_where = bool(str(body.get("where") or "").strip())
            sql = str(body.get("sql")) if name == "sql" and body.get("sql") is not None else None
            changes.append(Change(name, attrs, cols, has_where, sql, body.get(_LINE, line)))
        dbms = cs.get("dbms") or _tree_precondition_dbms(cs.get("preConditions"))
        out.append(ChangeSet(str(cs.get("id", "?")), dbms, changes, cs.get(_LINE, 1),
                             cs.get("context") or cs.get("contextFilter"), str(cs.get("comment") or "")))
    return out


# ---------------------------------------------------------------- Change -> Op

def _column(d: dict) -> Column:
    cons = d.get("constraints") if isinstance(d.get("constraints"), dict) else {}
    nullable: Optional[bool] = None
    if "nullable" in cons:
        nullable = not _is_false(cons["nullable"])
    if _is_true(cons.get("primaryKey", "")):
        nullable = False
    auto = _is_true(d.get("autoIncrement", ""))
    return Column(
        name=str(d.get("name", "?")).lower(),
        type=normalize_type(d.get("type")),
        nullable=True if nullable is None else nullable,
        has_default=any(k in d for k in _DEFAULT_KEYS),
        auto_increment=auto,
    )


def _low(v) -> Optional[str]:
    return str(v).lower() if v is not None else None


class _Ctx:
    def __init__(self, file, source, root, abspath, counter, targets, extra_sql):
        self.file, self.source, self.root, self.abspath = file, source, root, abspath
        self.counter, self.targets, self.extra_sql = counter, targets, extra_sql


def _change_ops(ch: Change, unit: str, ctx: _Ctx) -> list:
    a = ch.attrs
    table = _low(a.get("tableName"))
    sid = ctx.counter.next()

    def op(kind, tbl=table, **kw):
        return m.Op(kind=kind, table=tbl, file=ctx.file, line=ch.line, source=ctx.source,
                    unit=unit, statement=sid, **kw)

    n = ch.name
    if n in ("sql", "sqlFile"):
        if not dbms_applies(a.get("dbms"), ctx.targets):
            return []
        if n == "sql":
            return parse_sql(ch.sql or "", ctx.file, ctx.source, unit, ctx.counter, ch.line)
        return _sql_file_ops(a, unit, ctx)
    if n == "createTable":
        has_pk = any(_is_true((c.get("constraints") or {}).get("primaryKey", ""))
                     for c in ch.columns if isinstance(c.get("constraints"), dict))
        return [op(m.CREATE_TABLE, columns=[_column(c) for c in ch.columns], detail={"has_pk": has_pk})]
    if n == "dropTable":
        return [op(m.DROP_TABLE)]
    if n == "dropColumn":
        names = [_low(a["columnName"])] if a.get("columnName") else []
        names += [_low(c.get("name")) for c in ch.columns if c.get("name")]
        return [op(m.DROP_COLUMN, column=x) for x in names]
    if n == "addColumn":
        return [op(m.ADD_COLUMN, column=_low(c.get("name")), coldef=_column(c)) for c in ch.columns]
    if n == "renameTable":
        return [op(m.RENAME_TABLE, tbl=_low(a.get("oldTableName")), new_name=_low(a.get("newTableName")))]
    if n == "renameColumn":
        return [op(m.RENAME_COLUMN, column=_low(a.get("oldColumnName")), new_name=_low(a.get("newColumnName")))]
    if n == "modifyDataType":
        col = _low(a.get("columnName"))
        return [op(m.CHANGE_TYPE, column=col,
                   coldef=Column(name=col or "?", type=normalize_type(a.get("newDataType"))))]
    if n == "addNotNullConstraint":
        return [op(m.SET_NOT_NULL, column=_low(a.get("columnName")),
                   detail={"backfill": a.get("defaultNullValue") is not None})]
    if n == "addPrimaryKey":
        return [op(m.ADD_PRIMARY_KEY)]
    if n == "dropPrimaryKey":
        return [op(m.DROP_PRIMARY_KEY)]
    if n == "createIndex":
        kind = "unique" if _is_true(a.get("unique", "")) else "normal"
        return [op(m.ADD_INDEX, detail={"index_kind": kind})]
    if n == "addUniqueConstraint":
        return [op(m.ADD_INDEX, detail={"index_kind": "unique"})]
    if n == "addForeignKeyConstraint":
        return [op(m.ADD_FOREIGN_KEY, tbl=_low(a.get("baseTableName")))]
    if n == "update":
        return [op(m.UPDATE, detail={"has_where": ch.has_where})]
    if n == "delete":
        return [op(m.DELETE, detail={"has_where": ch.has_where})]
    return []


def _sql_file_ops(a: dict, unit: str, ctx: _Ctx) -> list:
    """Resolve <sqlFile path=...> without ever leaving the scanned root."""
    path = a.get("path")
    if not path or ctx.root is None:
        return []
    bases = [os.path.dirname(ctx.abspath), ctx.root]
    if not _is_true(a.get("relativeToChangelogFile", "")):
        bases.reverse()
    root_real = os.path.realpath(ctx.root)
    for base in bases:
        cand = os.path.realpath(os.path.join(base, str(path)))
        inside = cand == root_real or cand.startswith(root_real + os.sep)
        if inside and os.path.isfile(cand) and os.path.getsize(cand) <= 2_000_000:
            rel = os.path.relpath(cand, root_real)
            ctx.extra_sql.add(rel)
            with open(cand, "r", encoding="utf-8", errors="replace") as fh:
                return parse_sql(fh.read(), rel, ctx.source, unit, ctx.counter)
    return []


def parse_changelog(data: bytes, file: str, source: str, counter: Counter, targets: set,
                    root: Optional[str] = None, abspath: Optional[str] = None,
                    extra_sql: Optional[set] = None):
    """Returns (ops, number_of_changesets). Raises ChangelogError if it is not a changelog."""
    if source == "liquibase-xml":
        sets = _xml_changesets(data)
    elif source == "liquibase-yaml":
        if yaml is None:
            raise ChangelogError("PyYAML not installed (pip install pyyaml)")
        try:
            doc = yaml.load(data.decode("utf-8", errors="replace"), Loader=_LineLoader)
        except yaml.YAMLError as e:
            raise ChangelogError(f"invalid YAML: {e}") from e
        sets = _tree_changesets(doc)
    elif source == "liquibase-json":
        try:
            doc = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError as e:
            raise ChangelogError(f"invalid JSON: {e}") from e
        sets = _tree_changesets(doc)
    else:
        raise ChangelogError(f"unknown source {source}")
    ctx = _Ctx(file, source, root, abspath or file, counter, targets,
               extra_sql if extra_sql is not None else set())
    ops = []
    for cs in sets:
        if not dbms_applies(cs.dbms, targets) or not context_applies(cs.context, targets):
            continue
        unit = f"{file}#{cs.id}"
        ignores, bad = parse_ignore(cs.comment)     # a changeSet <comment> applies to all its changes
        for ch in cs.changes:
            for op in _change_ops(ch, unit, ctx):
                op.ignores = {**ignores, **op.ignores}
                op.ignore_invalid = op.ignore_invalid or bad
                ops.append(op)
    return ops, len(sets)


_CHANGESET_LINE = re.compile(r"^\s*--\s*changeset\s+(\S+)(.*)$", re.IGNORECASE)
_DBMS_ATTR = re.compile(r"\bdbms:\s*([!\w,]+)", re.IGNORECASE)


def parse_formatted_sql(text: str, file: str, counter: Counter, targets: set):
    """Liquibase "formatted SQL": `--changeset author:id` headers, `--rollback` lines are comments."""
    ops = []
    chunks = []   # (id, dbms, first_line, [lines])
    cur = None
    for no, line in enumerate(text.splitlines(), start=1):
        mt = _CHANGESET_LINE.match(line)
        if mt:
            dm = _DBMS_ATTR.search(mt.group(2))
            cur = (mt.group(1), dm.group(1) if dm else None, no + 1, [])
            chunks.append(cur)
        elif cur is not None:
            cur[3].append(line)
    for cid, dbms, first, lines in chunks:
        if not dbms_applies(dbms, targets):
            continue
        ops.extend(parse_sql("\n".join(lines), file, "liquibase-sql", f"{file}#{cid}", counter, first))
    return ops, len(chunks)
