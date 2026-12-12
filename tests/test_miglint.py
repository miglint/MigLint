import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from miglint import aggregate, liquibase  # noqa: E402
from miglint.rules import evaluate  # noqa: E402
from miglint.scan import scan  # noqa: E402
from miglint.sqlfront import Counter, normalize_type, parse_sql, split_statements  # noqa: E402

BASE = "CREATE TABLE t (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, a INT NULL, b VARCHAR(300) NOT NULL, c VARCHAR(20));"


def lint(later_sql, dialect="mysql", base=BASE):
    c = Counter()
    ops = parse_sql(base, "V1__a.sql", "flyway", "V1__a.sql", c)
    ops += parse_sql(later_sql, "V2__b.sql", "flyway", "V2__b.sql", c)
    return [(f.rule, f.severity) for f in evaluate(ops, dialect)]


class Tokenizer(unittest.TestCase):
    def test_comments_and_strings_do_not_split(self):
        sql = "INSERT INTO x VALUES ('a;b -- no', \"q;\"); /* ; */ -- ; \n# ;\nDROP TABLE y;"
        self.assertEqual(len(split_statements(sql)), 2)

    def test_keywords_inside_strings_are_ignored(self):
        self.assertEqual(lint("INSERT INTO t (c) VALUES ('DROP TABLE t; DELETE FROM t');"), [])

    def test_delimiter_and_routine_body(self):
        sql = "DELIMITER $$\nCREATE TRIGGER x BEFORE INSERT ON t FOR EACH ROW BEGIN DELETE FROM t; END$$\nDELIMITER ;\nDROP TABLE t;"
        self.assertEqual(lint(sql), [("ML002", "warning")])

    def test_routine_body_without_delimiter(self):
        sql = "CREATE PROCEDURE p() BEGIN DELETE FROM t; IF 1=1 THEN UPDATE t SET a=1; END IF; END; DROP TABLE t;"
        self.assertEqual(lint(sql), [("ML002", "warning")])

    def test_line_numbers(self):
        c = Counter()
        ops = parse_sql("-- x\n\n/* a\n b */\nDROP TABLE z;", "f", "flyway", "f", c)
        self.assertEqual(ops[0].line, 5)

    def test_normalize_type(self):
        self.assertEqual(normalize_type("int(11)"), normalize_type("INTEGER"))
        self.assertEqual(normalize_type("bigint(20) unsigned"), "BIGINT UNSIGNED")
        self.assertEqual(normalize_type("varchar( 255 )"), "VARCHAR(255)")
        self.assertIsNone(normalize_type("${type.id}"))


class Rules(unittest.TestCase):
    def test_ml001_type_change(self):
        self.assertEqual(lint("ALTER TABLE t MODIFY a BIGINT NULL;"), [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE `t` CHANGE `a` `a` VARCHAR(10);"), [("ML001", "error")])

    def test_ml001_same_type_is_silent(self):
        self.assertEqual(lint("ALTER TABLE t MODIFY a INT(11) NULL DEFAULT 3;"), [])

    def test_ml001_varchar(self):
        self.assertEqual(lint("ALTER TABLE t MODIFY b VARCHAR(500) NOT NULL;"), [])           # 300 -> 500
        self.assertEqual(lint("ALTER TABLE t MODIFY c VARCHAR(60);"), [])                     # 20 -> 60
        self.assertEqual(lint("ALTER TABLE t MODIFY c VARCHAR(200);"), [("ML001", "warning")])
        self.assertEqual(lint("ALTER TABLE t MODIFY b VARCHAR(100) NOT NULL;"), [("ML001", "error")])

    def test_ml001_enum_append_is_silent(self):
        base = "CREATE TABLE e (id INT PRIMARY KEY, s ENUM('A','B') NOT NULL);"
        self.assertEqual(lint("ALTER TABLE e MODIFY s ENUM('A','B','C') NOT NULL;", base=base), [])
        self.assertEqual(lint("ALTER TABLE e MODIFY s ENUM('B','A','C') NOT NULL;", base=base), [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE e MODIFY s ENUM('A') NOT NULL;", base=base), [("ML001", "error")])

    def test_ml001_unknown_table_is_warning(self):
        self.assertEqual(lint("ALTER TABLE other MODIFY x BIGINT;"), [("ML001", "warning")])

    def test_ml001_misc(self):
        self.assertEqual(lint("ALTER TABLE t DROP PRIMARY KEY;"), [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE t DROP PRIMARY KEY, ADD PRIMARY KEY (a);"),
                         [("ML001", "warning")])
        self.assertEqual(lint("ALTER TABLE t CONVERT TO CHARACTER SET utf8mb4;"), [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE t ADD FULLTEXT INDEX ft (c);"), [("ML001", "error")])
        self.assertEqual(lint("CREATE SPATIAL INDEX sp ON t (c);"), [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE t ADD INDEX i (a), LOCK = EXCLUSIVE;"), [("ML001", "error")])
        # foreign keys are deliberately not reported (too noisy to be useful)
        self.assertEqual(lint("ALTER TABLE t ADD CONSTRAINT fk FOREIGN KEY (a) REFERENCES o (id);"), [])
        self.assertEqual(lint("ALTER TABLE t ADD COLUMN g INT GENERATED ALWAYS AS (a + 1) STORED;"),
                         [("ML001", "error")])
        self.assertEqual(lint("ALTER TABLE t ADD COLUMN g INT AS (a + 1) VIRTUAL;"), [])

    def test_ml001_guard_and_plain_index(self):
        self.assertEqual(lint("ALTER TABLE t MODIFY a BIGINT NULL, ALGORITHM=INPLACE, LOCK=NONE;"), [])
        self.assertEqual(lint("CREATE INDEX i ON t (a); ALTER TABLE t ADD UNIQUE KEY u (c);"), [])

    def test_ml001_skipped_on_postgres(self):
        self.assertEqual(lint("ALTER TABLE t ALTER COLUMN a TYPE BIGINT;", "postgres"), [])
        self.assertEqual(lint("ALTER TABLE t ALTER COLUMN a TYPE BIGINT;", "mysql"), [("ML001", "error")])

    def test_ml002(self):
        self.assertEqual(lint("DROP TABLE IF EXISTS t, u;"), [("ML002", "warning")] * 2)
        self.assertEqual(lint("ALTER TABLE t DROP COLUMN a, DROP c;"), [("ML002", "warning")] * 2)
        self.assertEqual(lint("ALTER TABLE t DROP INDEX i, DROP FOREIGN KEY fk;"), [])
        self.assertEqual(lint("TRUNCATE t; DROP SCHEMA app;"), [("ML002", "warning")] * 2)
        self.assertEqual(lint("DROP TEMPORARY TABLE tmp;"), [])

    def test_ml003(self):
        self.assertEqual(lint("ALTER TABLE t RENAME COLUMN a TO a2;"), [("ML003", "warning")])
        self.assertEqual(lint("ALTER TABLE t RENAME TO t2;"), [("ML003", "warning")])
        self.assertEqual(lint("RENAME TABLE t TO t2, x TO y;"), [("ML003", "warning")] * 2)
        self.assertEqual(lint("ALTER TABLE t CHANGE a a2 INT NULL;"), [("ML003", "warning")])
        self.assertEqual(lint("ALTER TABLE t RENAME INDEX i TO j;"), [])

    def test_ml004(self):
        self.assertEqual(lint("ALTER TABLE t ADD COLUMN n INT NOT NULL;"), [("ML004", "warning")])
        self.assertEqual(lint("ALTER TABLE t ADD n INT NOT NULL DEFAULT 0, ADD COLUMN (m INT NOT NULL, k INT);"),
                         [("ML004", "warning")])
        self.assertEqual(lint("ALTER TABLE t MODIFY a INT NOT NULL;"), [("ML004", "warning")])
        self.assertEqual(lint("ALTER TABLE t MODIFY b VARCHAR(300) NOT NULL DEFAULT '';"), [])
        self.assertEqual(lint("ALTER TABLE t ALTER COLUMN a SET NOT NULL;", "postgres"), [("ML004", "warning")])
        self.assertEqual(lint("ALTER TABLE t ADD COLUMN x VARCHAR(9) COMMENT 'is NOT NULL later' DEFAULT NULL;"), [])

    def test_ml005(self):
        self.assertEqual(lint("UPDATE t SET a = 1;"), [("ML005", "warning")])
        self.assertEqual(lint("DELETE FROM t;"), [("ML005", "warning")])
        self.assertEqual(lint("UPDATE t SET a = (SELECT 1 FROM o WHERE o.id = 1);"), [("ML005", "warning")])
        self.assertEqual(lint("UPDATE t SET a = 1 WHERE id < 10; DELETE FROM t WHERE a IS NULL;"), [])

    def test_drop_and_recreate_is_silent(self):
        self.assertEqual(lint("DROP TABLE IF EXISTS t; CREATE TABLE t (id INT);"), [])

    def test_fresh_table_and_ignore(self):
        self.assertEqual(lint("CREATE TABLE n (id INT); ALTER TABLE n ADD x INT NOT NULL; DROP TABLE n;"), [])
        self.assertEqual(lint("-- miglint:ignore ML002: table unused since 3.2\nDROP TABLE t;"), [])
        self.assertEqual(lint("DROP TABLE t; -- miglint:ignore ML002: agreed with DBA\nDROP TABLE u;"),
                         [("ML002", "warning")])
        self.assertEqual(lint("/* miglint:ignore ML005: other rule */ DROP TABLE t;"), [("ML002", "warning")])
        # rule id and reason are mandatory: a malformed directive silences nothing and is reported
        self.assertEqual(sorted(lint("-- miglint:ignore ML002\nDROP TABLE t;")),
                         [("ML002", "warning"), ("ML900", "warning")])
        self.assertEqual(sorted(lint("-- miglint:ignore: because\nDROP TABLE t;")),
                         [("ML002", "warning"), ("ML900", "warning")])

    def test_suppressed_are_reported_with_reason(self):
        c = Counter()
        ops = parse_sql(BASE, "V1__a.sql", "flyway", "V1__a.sql", c)
        ops += parse_sql("-- miglint:ignore ML002, ML003: cleanup approved in JIRA-1\nALTER TABLE t DROP COLUMN a, RENAME COLUMN c TO d;",
                         "V2__b.sql", "flyway", "V2__b.sql", c)
        sup = []
        self.assertEqual(evaluate(ops, "mysql", sup), [])
        self.assertEqual([(x["rule"], x["reason"]) for x in sup],
                         [("ML002", "cleanup approved in JIRA-1"), ("ML003", "cleanup approved in JIRA-1")])

    def test_liquibase_comment_ignore(self):
        xml = b"""<databaseChangeLog>
          <changeSet id="1" author="a"><comment>miglint:ignore ML002: legacy table, no readers</comment>
            <dropTable tableName="t"/></changeSet>
          <changeSet id="2" author="a"><dropTable tableName="u"/></changeSet>
        </databaseChangeLog>"""
        ops, _ = liquibase.parse_changelog(xml, "c.xml", "liquibase-xml", Counter(), {"mysql"})
        sup = []
        self.assertEqual([f.table for f in evaluate(ops, "mysql", sup)], ["u"])
        self.assertEqual(sup[0]["reason"], "legacy table, no readers")


class Liquibase(unittest.TestCase):
    def test_dbms(self):
        my = {"mysql", "mariadb"}
        self.assertTrue(liquibase.dbms_applies(None, my))
        self.assertTrue(liquibase.dbms_applies("oracle, mysql", my))
        self.assertFalse(liquibase.dbms_applies("postgresql,h2", my))
        self.assertFalse(liquibase.dbms_applies("!mysql", my))
        self.assertTrue(liquibase.dbms_applies("!oracle", my))

    def test_xml_entities_rejected(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><databaseChangeLog>&b;</databaseChangeLog>'
        with self.assertRaises(liquibase.ChangelogError):
            liquibase.parse_changelog(bomb, "x.xml", "liquibase-xml", Counter(), {"mysql"})

    def test_precondition_dbms_and_context(self):
        xml = b"""<databaseChangeLog>
          <changeSet id="1" author="a"><preConditions onFail="MARK_RAN"><dbms type="postgresql"/></preConditions>
            <dropTable tableName="t"/></changeSet>
          <changeSet id="2" author="a" context="postgresql"><dropTable tableName="t"/></changeSet>
          <changeSet id="3" author="a" context="prod"><dropTable tableName="t"/></changeSet>
          <changeSet id="4" author="a"><preConditions><not><dbms type="mysql"/></not></preConditions>
            <dropTable tableName="t"/></changeSet>
        </databaseChangeLog>"""
        ops, _ = liquibase.parse_changelog(xml, "c.xml", "liquibase-xml", Counter(), {"mysql", "mariadb"})
        self.assertEqual(len(ops), 2)
        yml = b"""databaseChangeLog:
  - changeSet:
      id: 1
      author: a
      preConditions:
        onFail: MARK_RAN
        dbms:
          type: postgresql
      changes:
        - dropTable:
            tableName: t
"""
        ops, _ = liquibase.parse_changelog(yml, "c.yml", "liquibase-yaml", Counter(), {"mysql", "mariadb"})
        self.assertEqual(ops, [])

    def test_json_changelog(self):
        doc = b'{"databaseChangeLog":[{"changeSet":{"id":"1","author":"a","changes":[{"dropTable":{"tableName":"T"}},{"addColumn":{"tableName":"u","columns":[{"column":{"name":"c","type":"int","constraints":{"nullable":false}}}]}}]}}]}'
        ops, n = liquibase.parse_changelog(doc, "c.json", "liquibase-json", Counter(), {"mysql"})
        self.assertEqual(n, 1)
        self.assertEqual(sorted(f.rule for f in evaluate(ops, "mysql")), ["ML002", "ML004"])


class Examples(unittest.TestCase):
    def counts(self, name):
        res = scan(os.path.join(ROOT, "examples", name))
        out = {}
        for f in res.findings:
            out[f.rule] = out.get(f.rule, 0) + 1
        return out

    def test_examples(self):
        self.assertEqual(self.counts("flyway-mysql"), {"ML001": 6, "ML002": 2, "ML003": 2, "ML004": 2, "ML005": 2})
        self.assertEqual(self.counts("flyway-safe"), {})
        self.assertEqual(self.counts("liquibase-xml"), {"ML001": 2, "ML002": 1, "ML003": 1, "ML004": 2, "ML005": 1})
        self.assertEqual(self.counts("liquibase-yaml"), {"ML001": 2, "ML002": 2, "ML003": 1, "ML004": 1, "ML005": 2})


class Aggregate(unittest.TestCase):
    def test_aggregate_is_anonymous(self):
        ex = os.path.join(ROOT, "examples")
        targets = [os.path.join(ex, d) for d in sorted(os.listdir(ex))]
        result = aggregate.run(targets, log=lambda s: None, delay=0)
        blob = repr(result) + aggregate.to_markdown(result["summary"])
        for leak in ("orders", "invoice", "shipment", "V2__", "examples", ".sql", ".xml"):
            self.assertNotIn(leak, blob)
        self.assertEqual(result["summary"]["analyzed"], len(targets))

    def test_clone_local_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "V1__x.sql"), "w") as fh:
                fh.write("DROP TABLE a;")
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
            for cmd in (["git", "init", "-q"], ["git", "add", "."], ["git", "commit", "-q", "-m", "x"]):
                subprocess.run(cmd, cwd=src, check=True, env=env)
            dest = os.path.join(tmp, "dest")
            self.assertTrue(aggregate.clone("file://" + src, dest))
            self.assertEqual(len(scan(dest).findings), 1)


class Config(unittest.TestCase):
    def run_with(self, yml):
        from miglint.scan import load_config
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "V1__a.sql"), "w") as fh:
                fh.write("CREATE TABLE big (id INT, a INT); CREATE TABLE tiny (id INT, a INT);")
            with open(os.path.join(tmp, "V2__b.sql"), "w") as fh:
                fh.write("ALTER TABLE big MODIFY a BIGINT; UPDATE big SET a = 1; ALTER TABLE big DROP COLUMN id;\n"
                         "ALTER TABLE tiny MODIFY a BIGINT; UPDATE tiny SET a = 1; ALTER TABLE tiny DROP COLUMN id;")
            if yml is not None:
                with open(os.path.join(tmp, ".miglint.yml"), "w") as fh:
                    fh.write(yml)
            res = scan(tmp, "mysql", config=load_config(tmp))
            return sorted((f.table, f.rule, f.severity) for f in res.findings)

    def test_defaults(self):
        self.assertEqual(self.run_with(None), [
            ("big", "ML001", "error"), ("big", "ML002", "warning"), ("big", "ML005", "warning"),
            ("tiny", "ML001", "error"), ("tiny", "ML002", "warning"), ("tiny", "ML005", "warning")])

    def test_size_hints_and_overrides(self):
        got = self.run_with("tables:\n  big: large\n  tiny: small\nrules:\n  ML002: error\n")
        self.assertEqual(got, [
            ("big", "ML001", "error"), ("big", "ML002", "error"), ("big", "ML005", "error"),
            ("tiny", "ML002", "error")])
        self.assertEqual([r for _t, r, _s in self.run_with("rules:\n  ML001: 'off'\n")],
                         ["ML002", "ML005", "ML002", "ML005"])

    def test_bad_config(self):
        with self.assertRaises(SystemExit):
            self.run_with("tables:\n  big: huge\n")


class Baseline(unittest.TestCase):
    def test_generated_baseline_primary_key_is_silent(self):
        xml = """<databaseChangeLog>
          <changeSet id="1" author="x (generated)"><createTable tableName="t"><column name="a" type="int"/></createTable></changeSet>
          <changeSet id="2" author="x (generated)"><addPrimaryKey tableName="t" columnNames="a"/></changeSet>
          <changeSet id="3" author="y"><dropPrimaryKey tableName="t"/></changeSet>
          <changeSet id="4" author="y"><addPrimaryKey tableName="t" columnNames="a"/></changeSet>
        </databaseChangeLog>"""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "changelog.xml"), "w") as fh:
                fh.write(xml)
            got = [(f.rule, f.severity, f.line) for f in scan(tmp, "mysql").findings]
            # only the later drop (error) and the re-add (warning) are reported
            self.assertEqual([(r, s) for r, s, _l in got], [("ML001", "error"), ("ML001", "warning")])

    def test_sql_baseline(self):
        c = Counter()
        ops = parse_sql("CREATE TABLE n (a INT);", "V1__a.sql", "flyway", "V1__a.sql", c)
        ops += parse_sql("ALTER TABLE n ADD PRIMARY KEY (a);", "V2__b.sql", "flyway", "V2__b.sql", c)
        self.assertEqual([(f.rule, f.severity) for f in evaluate(ops, "mysql")], [("ML001", "warning")])


class PullRequestMode(unittest.TestCase):
    def test_diff_base_and_sarif(self):
        import io, json
        from contextlib import redirect_stdout
        from miglint.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")

            def git(*a):
                subprocess.run(["git", *a], cwd=tmp, check=True, env=env, capture_output=True)

            os.makedirs(os.path.join(tmp, "db"))
            with open(os.path.join(tmp, "db", "V1__a.sql"), "w") as fh:
                fh.write("CREATE TABLE t (id INT, a INT);\n")
            with open(os.path.join(tmp, "db", "V2__b.sql"), "w") as fh:
                fh.write("ALTER TABLE t DROP COLUMN a;\n")
            git("init", "-q")
            git("add", ".")
            git("commit", "-q", "-m", "base")
            with open(os.path.join(tmp, "db", "V3__c.sql"), "w") as fh:
                fh.write("ALTER TABLE t MODIFY id BIGINT;\n")
            git("add", ".")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["scan", tmp, "--diff-base", "HEAD", "--format", "sarif", "--dialect", "mysql"])
            doc = json.loads(buf.getvalue())
            results = doc["runs"][0]["results"]
            self.assertEqual(rc, 1)
            # the old DROP COLUMN (V2) is history; only the new type change (known INT -> BIGINT) is reported
            self.assertEqual([(r["ruleId"], r["level"]) for r in results], [("ML001", "error")])
            self.assertTrue(results[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].endswith("V3__c.sql"))


class LiquibaseDialect(unittest.TestCase):
    def test_multi_db_changelog_is_read_as_mysql(self):
        xml = """<databaseChangeLog>
          <changeSet id="1" author="a"><createTable tableName="t"><column name="c" type="datetime"/></createTable></changeSet>
          <changeSet id="2" author="a" context="postgresql"><sql>ALTER TABLE t ALTER COLUMN c TYPE TIMESTAMPTZ USING c::timestamptz;</sql></changeSet>
          <changeSet id="3" author="a" context="mysql"><modifyDataType tableName="t" columnName="c" newDataType="datetime(6)"/></changeSet>
        </databaseChangeLog>"""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "changelog.xml"), "w") as fh:
                fh.write(xml)
            res = scan(tmp)
            self.assertEqual([(f.rule, f.severity) for f in res.findings], [("ML001", "error")])


if __name__ == "__main__":
    unittest.main()
