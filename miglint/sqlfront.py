"""SQL frontend: tokenizer, statement splitter and a partial DDL parser.

This is NOT a full MySQL grammar. It tokenizes properly (comments, strings, quoted
identifiers, DELIMITER, routine bodies) and then parses exactly the statement shapes the
rules need: CREATE TABLE / CREATE INDEX / ALTER TABLE / DROP / RENAME / TRUNCATE /
UPDATE / DELETE. Anything else is ignored on purpose (no guessing).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from . import model as m
from .model import Column

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_NUM = re.compile(r"\d+(?:\.\d+)?")
_DOLLAR = re.compile(r"\$[A-Za-z_]*\$")
# Stable public syntax:  miglint:ignore ML002[,ML003]: <reason>     (rule ids and reason are mandatory)
_IGNORE = re.compile(r"miglint:ignore\b[ \t]*([^:\n\r*]*)(?::[ \t]*([^\n\r]*))?")


def parse_ignore(text: str):
    """Returns ({rule: reason}, invalid) for a comment text. invalid=True when the directive is
    present but lacks a rule id or a reason; such a directive silences nothing."""
    mt = _IGNORE.search(text or "")
    if not mt:
        return {}, False
    ids = [x.strip().upper() for x in mt.group(1).replace(",", " ").split()]
    reason = (mt.group(2) or "").replace("*/", "").replace("-->", "").strip()
    if not ids or not reason or not all(re.fullmatch(r"ML\d{3}", i) for i in ids):
        return {}, True
    return {i: reason for i in ids}, False

_INT_TYPES = {"TINYINT", "SMALLINT", "MEDIUMINT", "INT", "BIGINT"}
_TYPE_ALIASES = {
    "INTEGER": "INT", "BOOL": "TINYINT", "BOOLEAN": "TINYINT", "NUMERIC": "DECIMAL",
    "DEC": "DECIMAL", "CHARACTER VARYING": "VARCHAR", "NVARCHAR": "VARCHAR",
}


def normalize_type(raw: Optional[str]) -> Optional[str]:
    """Normalise a column type so equal types compare equal (INT(11) == INTEGER)."""
    if not raw:
        return None
    t = re.sub(r"\s+", " ", str(raw).strip().upper())
    if "${" in t:
        return None  # Liquibase property placeholder: unknown
    t = re.sub(r"^JAVA\.SQL\.TYPES\.", "", t)
    unsigned = " UNSIGNED" in t
    t = t.replace(" UNSIGNED", "").replace(" ZEROFILL", "").replace(" SIGNED", "")
    # Leading type name (+ optional args); trailing modifiers such as "NULL" or "BINARY" are not type.
    mt = re.match(r"^([A-Z_][A-Z_0-9]*(?: (?:PRECISION|VARYING))?)\s*(\([^)]*\))?", t)
    if not mt:
        return t
    base, args = mt.group(1).strip(), (mt.group(2) or "").replace(" ", "")
    base = _TYPE_ALIASES.get(base, base)
    if base in _INT_TYPES:
        args = ""  # display width has no storage meaning
    return base + args + (" UNSIGNED" if unsigned else "")


@dataclass
class Tok:
    kind: str   # word | qident | dstring | string | number | punct
    value: str
    line: int

    def is_kw(self, *kws: str) -> bool:
        return self.kind == "word" and self.value.upper() in kws

    def is_p(self, ch: str) -> bool:
        return self.kind == "punct" and self.value == ch


@dataclass
class Statement:
    tokens: list
    line: int
    comments: list = field(default_factory=list)

    def ignores(self):
        out, invalid = {}, False
        for c in self.comments:
            got, bad = parse_ignore(c)
            out.update(got)
            invalid = invalid or bad
        return out, invalid


def split_statements(text: str, base_line: int = 1) -> list:
    stmts: list = []
    cur: list = []
    comments: list = []
    delim = ";"
    i, n, line = 0, len(text), base_line
    last_end_line = -1
    routine_depth = 0
    prev_end = False

    def in_routine() -> bool:
        if not cur or not cur[0].is_kw("CREATE"):
            return False
        return any(t.is_kw("PROCEDURE", "FUNCTION", "TRIGGER", "EVENT") for t in cur[1:14])

    def flush():
        nonlocal cur, comments, last_end_line, routine_depth, prev_end
        if cur:
            stmts.append(Statement(cur, cur[0].line, comments))
            comments = []
        cur = []
        last_end_line = line
        routine_depth = 0
        prev_end = False

    def add_comment(body: str, at_line: int):
        if not cur and stmts and at_line == last_end_line:
            stmts[-1].comments.append(body)   # trailing comment on the statement's last line
        else:
            comments.append(body)

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if text.startswith("--", i) or c == "#":
            j = text.find("\n", i)
            j = n if j < 0 else j
            add_comment(text[i:j], line)
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            add_comment(text[i:j], line)
            line += text.count("\n", i, j)
            i = j
            continue
        if text.startswith(delim, i) and not (routine_depth > 0 and in_routine()):
            flush()
            i += len(delim)
            continue
        if c in "'\"":
            j = i + 1
            buf = []
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if ch == c:
                    if j + 1 < n and text[j + 1] == c:
                        buf.append(c)
                        j += 2
                        continue
                    break
                buf.append(ch)
                j += 1
            cur.append(Tok("string" if c == "'" else "dstring", "".join(buf), line))
            line += text.count("\n", i, min(j + 1, n))
            i = j + 1
            continue
        if c == "`":
            j = text.find("`", i + 1)
            j = n if j < 0 else j
            cur.append(Tok("qident", text[i + 1:j], line))
            i = j + 1
            continue
        if c == "$":
            mt = _DOLLAR.match(text, i)
            if mt:
                tag = mt.group(0)
                j = text.find(tag, mt.end())
                j = n if j < 0 else j
                cur.append(Tok("string", text[mt.end():j], line))
                line += text.count("\n", i, j)
                i = j + len(tag)
                continue
        mt = _WORD.match(text, i)
        if mt:
            w = mt.group(0)
            cut = w.find(delim) if delim != ";" else -1
            if cut > 0:
                w = w[:cut]                     # e.g. "END$$" with DELIMITER $$
            up = w.upper()
            if up == "DELIMITER" and not cur:
                j = text.find("\n", i)
                j = n if j < 0 else j
                new = text[mt.end():j].strip()
                if new:
                    delim = new
                i = j
                continue
            tok = Tok("word", w, line)
            cur.append(tok)
            if in_routine():
                if prev_end and up in ("IF", "LOOP", "WHILE", "REPEAT"):
                    routine_depth += 1          # "END IF" etc. did not close a block
                elif prev_end and up == "CASE":
                    pass                        # "END CASE" already counted
                elif up in ("BEGIN", "CASE"):
                    routine_depth += 1
                elif up == "END":
                    routine_depth -= 1
                prev_end = up == "END"
            i += len(w)
            continue
        mt = _NUM.match(text, i)
        if mt:
            cur.append(Tok("number", mt.group(0), line))
            i = mt.end()
            continue
        cur.append(Tok("punct", c, line))
        prev_end = False
        i += 1
    flush()
    return stmts


class _P:
    def __init__(self, toks: list):
        self.t = toks
        self.i = 0

    def peek(self, k: int = 0) -> Optional[Tok]:
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def next(self) -> Optional[Tok]:
        tok = self.peek()
        self.i += 1
        return tok

    def kw(self, *kws: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.is_kw(*kws):
            self.i += 1
            return True
        return False

    def seq(self, *kws: str) -> bool:
        for k, w in enumerate(kws):
            tok = self.peek(k)
            if tok is None or not tok.is_kw(w):
                return False
        self.i += len(kws)
        return True

    def p(self, ch: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.is_p(ch):
            self.i += 1
            return True
        return False

    def name(self) -> Optional[str]:
        """Possibly qualified identifier; returns the last part, lower-cased."""
        tok = self.peek()
        if tok is None or tok.kind not in ("word", "qident", "dstring"):
            return None
        self.i += 1
        last = tok.value
        while self.peek() is not None and self.peek().is_p("."):
            nxt = self.peek(1)
            if nxt is None or nxt.kind not in ("word", "qident", "dstring"):
                break
            self.i += 2
            last = nxt.value
        return last.lower()

    def rest(self) -> list:
        return self.t[self.i:]


def _split_top(toks: list) -> list:
    """Split a token list on commas at parenthesis depth 0."""
    parts, cur, depth = [], [], 0
    for tok in toks:
        if tok.is_p("("):
            depth += 1
        elif tok.is_p(")"):
            depth -= 1
        if tok.is_p(",") and depth == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        parts.append(cur)
    return parts


def _paren_group(toks: list, start: int):
    """toks[start] must be '('. Returns (inner tokens, index after matching ')')."""
    depth = 0
    for j in range(start, len(toks)):
        if toks[j].is_p("("):
            depth += 1
        elif toks[j].is_p(")"):
            depth -= 1
            if depth == 0:
                return toks[start + 1:j], j + 1
    return toks[start + 1:], len(toks)


_TWO_WORD_TYPES = {("DOUBLE", "PRECISION"), ("CHARACTER", "VARYING"), ("LONG", "VARCHAR")}


def parse_coldef(name: str, toks: list) -> Column:
    col = Column(name=name)
    i = 0
    if toks and toks[0].kind == "word":
        typ = toks[0].value.upper()
        i = 1
        if i < len(toks) and toks[i].kind == "word" and (typ, toks[i].value.upper()) in _TWO_WORD_TYPES:
            typ += " " + toks[i].value.upper()
            i += 1
        if i < len(toks) and toks[i].is_p("("):
            inner, i = _paren_group(toks, i)
            typ += "(" + "".join(t.value for t in inner) + ")"
        while i < len(toks) and toks[i].is_kw("UNSIGNED", "ZEROFILL", "SIGNED"):
            if toks[i].is_kw("UNSIGNED"):
                typ += " UNSIGNED"
            i += 1
        col.type = normalize_type(typ)
        if typ in ("SERIAL", "BIGSERIAL", "SMALLSERIAL"):
            col.auto_increment = True
    depth = 0
    not_null = col.auto_increment
    j = i
    while j < len(toks):
        tok = toks[j]
        if tok.is_p("("):
            depth += 1
        elif tok.is_p(")"):
            depth -= 1
        elif depth == 0 and tok.kind == "word":
            up = tok.value.upper()
            nxt = toks[j + 1] if j + 1 < len(toks) else None
            if up == "NOT" and nxt is not None and nxt.is_kw("NULL"):
                not_null = True
            elif up == "DEFAULT":
                col.has_default = True
            elif up == "AUTO_INCREMENT":
                col.auto_increment = True
            elif up == "PRIMARY":
                not_null = True
            elif up == "GENERATED" or (up == "AS" and nxt is not None and nxt.is_p("(")):
                if col.generated is None:
                    col.generated = "virtual"
            elif up == "IDENTITY":
                col.auto_increment = True
                col.generated = None
            elif up in ("STORED", "PERSISTENT") and col.generated:
                col.generated = "stored"
        j += 1
    col.nullable = not not_null
    return col


_TABLE_CONSTRAINT_KW = ("PRIMARY", "KEY", "INDEX", "UNIQUE", "CONSTRAINT", "FOREIGN",
                        "FULLTEXT", "SPATIAL", "CHECK", "LIKE", "EXCLUDE")


def _options(toks: list, detail: dict) -> None:
    """Pick ALGORITHM / LOCK options out of a token list (depth 0)."""
    depth = 0
    for j, tok in enumerate(toks):
        if tok.is_p("("):
            depth += 1
        elif tok.is_p(")"):
            depth -= 1
        elif depth == 0 and tok.is_kw("ALGORITHM", "LOCK"):
            k = j + 1
            if k < len(toks) and toks[k].is_p("="):
                k += 1
            if k < len(toks) and toks[k].kind == "word":
                detail[tok.value.lower()] = toks[k].value.upper()


def _proto(kind, table, line, **kw) -> dict:
    d = {"kind": kind, "table": table, "line": line}
    d.update(kw)
    return d


def _create(p: _P) -> list:
    first = p.next()
    index_kind = "normal"
    temporary = False
    while True:
        if p.seq("OR", "REPLACE") or p.kw("ONLINE", "OFFLINE", "UNLOGGED", "GLOBAL", "LOCAL"):
            continue
        if p.kw("TEMPORARY", "TEMP"):
            temporary = True
            continue
        tok = p.peek()
        if tok is not None and tok.is_kw("UNIQUE", "FULLTEXT", "SPATIAL"):
            index_kind = tok.value.lower()
            p.next()
            continue
        break
    if p.kw("TABLE"):
        p.seq("IF", "NOT", "EXISTS")
        name = p.name()
        if not name or temporary:
            return []
        cols = []
        has_pk = False
        rest = p.rest()
        if rest and rest[0].is_p("("):
            inner, _ = _paren_group(rest, 0)
            for item in _split_top(inner):
                if not item:
                    continue
                if any(t.is_kw("PRIMARY") for t in item):
                    has_pk = True
                if item[0].is_kw(*_TABLE_CONSTRAINT_KW):
                    continue
                if item[0].kind in ("word", "qident", "dstring"):
                    cols.append(parse_coldef(item[0].value.lower(), item[1:]))
        return [_proto(m.CREATE_TABLE, name, first.line, columns=cols, detail={"has_pk": has_pk})]
    if p.kw("INDEX"):
        detail = {"index_kind": index_kind}
        if p.kw("CONCURRENTLY"):
            detail["concurrently"] = True
        p.seq("IF", "NOT", "EXISTS")
        if not (p.peek() is not None and p.peek().is_kw("ON")):
            p.name()
        if p.kw("USING"):
            p.next()
        if not p.kw("ON"):
            return []
        p.kw("ONLY")
        table = p.name()
        if not table:
            return []
        _options(p.rest(), detail)
        return [_proto(m.ADD_INDEX, table, first.line, detail=detail)]
    return []


def _drop(p: _P) -> list:
    first = p.next()
    if p.kw("TEMPORARY"):
        return []
    if p.kw("TABLE"):
        p.seq("IF", "EXISTS")
        out = []
        while True:
            name = p.name()
            if not name:
                break
            out.append(_proto(m.DROP_TABLE, name, first.line))
            if not p.p(","):
                break
        return out
    if p.kw("DATABASE", "SCHEMA"):
        p.seq("IF", "EXISTS")
        name = p.name()
        return [_proto(m.DROP_DATABASE, name, first.line)] if name else []
    return []


def _rename(p: _P) -> list:
    first = p.next()
    if not p.kw("TABLE", "TABLES"):
        return []
    out = []
    while True:
        old = p.name()
        if not old or not p.kw("TO"):
            break
        new = p.name()
        if not new:
            break
        out.append(_proto(m.RENAME_TABLE, old, first.line, new_name=new))
        if not p.p(","):
            break
    return out


def _alter_spec(toks: list, table: str) -> list:
    s = _P(toks)
    first = s.peek()
    if first is None:
        return []
    line = first.line
    if s.kw("ADD"):
        explicit_col = s.kw("COLUMN")
        if explicit_col:
            s.seq("IF", "NOT", "EXISTS")
        tok = s.peek()
        if tok is None:
            return []
        if tok.is_p("("):
            inner, _ = _paren_group(s.rest(), 0)
            out = []
            for item in _split_top(inner):
                if item and item[0].kind in ("word", "qident", "dstring"):
                    out.append(_proto(m.ADD_COLUMN, table, line,
                                      column=item[0].value.lower(),
                                      coldef=parse_coldef(item[0].value.lower(), item[1:])))
            return out
        if not explicit_col:
            if s.kw("CONSTRAINT"):
                nxt = s.peek()
                if nxt is not None and not nxt.is_kw("PRIMARY", "UNIQUE", "FOREIGN", "CHECK"):
                    s.next()
            if s.seq("PRIMARY", "KEY"):
                return [_proto(m.ADD_PRIMARY_KEY, table, line)]
            if s.kw("UNIQUE"):
                return [_proto(m.ADD_INDEX, table, line, detail={"index_kind": "unique"})]
            if s.seq("FOREIGN", "KEY"):
                return [_proto(m.ADD_FOREIGN_KEY, table, line)]
            if s.kw("FULLTEXT"):
                return [_proto(m.ADD_INDEX, table, line, detail={"index_kind": "fulltext"})]
            if s.kw("SPATIAL"):
                return [_proto(m.ADD_INDEX, table, line, detail={"index_kind": "spatial"})]
            if s.kw("INDEX", "KEY"):
                return [_proto(m.ADD_INDEX, table, line, detail={"index_kind": "normal"})]
            if s.kw("CHECK", "PARTITION"):
                return []
        name = s.name()
        if not name:
            return []
        return [_proto(m.ADD_COLUMN, table, line, column=name, coldef=parse_coldef(name, s.rest()))]
    if s.kw("DROP"):
        if s.kw("COLUMN"):
            s.seq("IF", "EXISTS")
            name = s.name()
            return [_proto(m.DROP_COLUMN, table, line, column=name)] if name else []
        if s.seq("PRIMARY", "KEY"):
            return [_proto(m.DROP_PRIMARY_KEY, table, line)]
        if s.kw("INDEX", "KEY", "FOREIGN", "CONSTRAINT", "CHECK", "PARTITION", "DEFAULT"):
            return []
        name = s.name()
        return [_proto(m.DROP_COLUMN, table, line, column=name)] if name else []
    if s.kw("MODIFY"):
        s.kw("COLUMN")
        s.seq("IF", "EXISTS")
        name = s.name()
        if not name:
            return []
        return [_proto(m.MODIFY_COLUMN, table, line, column=name, coldef=parse_coldef(name, s.rest()))]
    if s.kw("CHANGE"):
        s.kw("COLUMN")
        s.seq("IF", "EXISTS")
        old = s.name()
        new = s.name()
        if not old or not new:
            return []
        out = [_proto(m.MODIFY_COLUMN, table, line, column=old, coldef=parse_coldef(old, s.rest()))]
        if old != new:
            out.append(_proto(m.RENAME_COLUMN, table, line, column=old, new_name=new))
        return out
    if s.kw("RENAME"):
        if s.kw("COLUMN"):
            old = s.name()
            if old and s.kw("TO"):
                new = s.name()
                if new:
                    return [_proto(m.RENAME_COLUMN, table, line, column=old, new_name=new)]
            return []
        if s.kw("INDEX", "KEY", "CONSTRAINT"):
            return []
        s.kw("TO", "AS")
        new = s.name()
        return [_proto(m.RENAME_TABLE, table, line, new_name=new)] if new else []
    if s.seq("CONVERT", "TO"):
        return [_proto(m.CONVERT_CHARSET, table, line)]
    if first.is_kw("ALGORITHM", "LOCK"):
        detail: dict = {}
        _options(toks, detail)
        return [_proto(m.ALTER_OPTION, table, line, detail=detail)] if detail else []
    if s.kw("ALTER"):
        s.kw("COLUMN")
        name = s.name()
        if not name:
            return []
        if s.seq("SET", "NOT", "NULL"):
            return [_proto(m.SET_NOT_NULL, table, line, column=name, detail={"backfill": False})]
        if s.seq("SET", "DATA", "TYPE") or s.kw("TYPE"):
            return [_proto(m.CHANGE_TYPE, table, line, column=name, coldef=parse_coldef(name, s.rest()))]
        return []
    return []


def _alter(p: _P) -> list:
    p.next()
    while p.kw("ONLINE", "OFFLINE", "IGNORE"):
        pass
    if not p.kw("TABLE"):
        return []
    p.seq("IF", "EXISTS")
    p.kw("ONLY")
    table = p.name()
    if not table:
        return []
    out = []
    for spec in _split_top(p.rest()):
        out.extend(_alter_spec(spec, table))
    return out


def _has_top_where(toks: list) -> bool:
    depth = 0
    for tok in toks:
        if tok.is_p("("):
            depth += 1
        elif tok.is_p(")"):
            depth -= 1
        elif depth == 0 and tok.is_kw("WHERE"):
            return True
    return False


def _dml(p: _P) -> list:
    first = p.next()
    if first.is_kw("UPDATE"):
        while p.kw("LOW_PRIORITY", "IGNORE", "ONLY"):
            pass
        table = p.name()
        if not table or not any(t.is_kw("SET") for t in p.rest()):
            return []
        return [_proto(m.UPDATE, table, first.line, detail={"has_where": _has_top_where(p.rest())})]
    while p.kw("LOW_PRIORITY", "QUICK", "IGNORE"):
        pass
    if not p.kw("FROM"):
        return []
    p.kw("ONLY")
    table = p.name()
    if not table:
        return []
    return [_proto(m.DELETE, table, first.line, detail={"has_where": _has_top_where(p.rest())})]


def parse_statement(st: Statement) -> list:
    p = _P(st.tokens)
    tok = p.peek()
    if tok is None or tok.kind != "word":
        return []
    up = tok.value.upper()
    if up == "CREATE":
        return _create(p)
    if up == "DROP":
        return _drop(p)
    if up == "TRUNCATE":
        p.next()
        p.kw("TABLE")
        name = p.name()
        return [_proto(m.TRUNCATE, name, tok.line)] if name else []
    if up == "RENAME":
        return _rename(p)
    if up == "ALTER":
        return _alter(p)
    if up in ("UPDATE", "DELETE"):
        return _dml(p)
    return []


class Counter:
    """Hands out statement ids that are unique across one scan."""
    def __init__(self):
        self.n = 0

    def next(self) -> int:
        self.n += 1
        return self.n


def parse_sql(text: str, file: str, source: str, unit: str, counter: Counter,
              base_line: int = 1, inherited_ignores=None) -> list:
    """Parse SQL text into a list of model.Op."""
    ops = []
    for st in split_statements(text, base_line):
        protos = parse_statement(st)
        if not protos:
            continue
        sid = counter.next()
        ignores, bad_ignore = st.ignores()
        if inherited_ignores:
            ignores = {**inherited_ignores[0], **ignores}
            bad_ignore = bad_ignore or inherited_ignores[1]
        guard = False
        for pr in protos:
            d = pr.get("detail") or {}
            if d.get("lock") == "NONE" or d.get("algorithm") == "INSTANT" or d.get("concurrently"):
                guard = True
        for pr in protos:
            ops.append(m.Op(
                kind=pr["kind"], table=pr["table"], file=file, line=pr["line"], source=source,
                unit=unit, statement=sid, column=pr.get("column"), new_name=pr.get("new_name"),
                coldef=pr.get("coldef"), columns=pr.get("columns") or [],
                detail=pr.get("detail") or {}, ignores=ignores, ignore_invalid=bad_ignore,
                online_guard=guard))
    return ops
