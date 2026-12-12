"""Intermediate representation shared by every frontend (Flyway SQL, Liquibase XML/YAML/JSON/SQL).

Frontends turn files into a flat list of `Op`. Rules only ever look at `Op`, never at
the original syntax. That is what lets one rule cover SQL and Liquibase changelogs at once,
and what a future module (e.g. API breaking-change guard) would plug into.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Operation kinds
CREATE_TABLE = "create_table"
DROP_TABLE = "drop_table"
DROP_DATABASE = "drop_database"
TRUNCATE = "truncate"
RENAME_TABLE = "rename_table"
ADD_COLUMN = "add_column"
DROP_COLUMN = "drop_column"
RENAME_COLUMN = "rename_column"
MODIFY_COLUMN = "modify_column"      # full column redefinition (MySQL MODIFY / CHANGE)
CHANGE_TYPE = "change_type"          # type-only change (Liquibase modifyDataType, PG ALTER COLUMN TYPE)
SET_NOT_NULL = "set_not_null"        # Liquibase addNotNullConstraint, PG SET NOT NULL
ADD_PRIMARY_KEY = "add_primary_key"
DROP_PRIMARY_KEY = "drop_primary_key"
ADD_INDEX = "add_index"              # detail["index_kind"] in normal|unique|fulltext|spatial
ADD_FOREIGN_KEY = "add_foreign_key"
CONVERT_CHARSET = "convert_charset"
ALTER_OPTION = "alter_option"        # detail["algorithm"], detail["lock"]
UPDATE = "update"                    # detail["has_where"]
DELETE = "delete"                    # detail["has_where"]


@dataclass
class Column:
    name: str
    type: Optional[str] = None           # normalised, upper case, e.g. "VARCHAR(255)"
    nullable: Optional[bool] = None      # None = not stated / unknown
    has_default: bool = False
    auto_increment: bool = False
    generated: Optional[str] = None      # "stored" | "virtual" | None


@dataclass
class Op:
    kind: str
    table: Optional[str]
    file: str
    line: int
    source: str                          # flyway | liquibase-xml | liquibase-yaml | liquibase-json | liquibase-sql
    unit: str                            # migration unit: Flyway file or Liquibase changeSet
    statement: int = 0                   # id of the SQL statement / Liquibase change this op came from
    column: Optional[str] = None
    new_name: Optional[str] = None
    coldef: Optional[Column] = None
    columns: list = field(default_factory=list)   # for create_table
    detail: dict = field(default_factory=dict)
    ignores: dict = field(default_factory=dict)   # {rule id: reason} from `miglint:ignore`
    ignore_invalid: bool = False         # a miglint:ignore without rule id or reason was found
    online_guard: bool = False           # statement carries LOCK=NONE or ALGORITHM=INSTANT


@dataclass
class Finding:
    rule: str
    severity: str                        # error | warning
    file: str
    line: int
    table: Optional[str]
    message: str
    hint: str
    source: str
    doc: str = ""

    def as_dict(self) -> dict:
        return {
            "rule": self.rule, "severity": self.severity, "file": self.file, "line": self.line,
            "table": self.table, "message": self.message, "hint": self.hint, "source": self.source,
            "doc": self.doc,
        }
