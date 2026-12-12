# miglint

A deterministic safety check for **Flyway** and **Liquibase** migrations, MySQL/MariaDB first.

It reads your `db/migration` folder or your XML/YAML/JSON changelog as it is and tells you which
changes would copy a table, block writes, or break the application version that is still running
during a rolling deploy. No database connection, no server, no AI. Your SQL never leaves the machine
that runs the check.

**Website and Team waitlist:** <https://miglint.help-miglint.workers.dev>

![GitHub pull request diff with two miglint annotations: a failing ML001 check on an ALTER TABLE that changes a column from VARCHAR(255) to TEXT, and an ML003 warning on a column rename](assets/pr-preview.png)

> **Status: early release (0.1).** The rule set is small, the SQL parser is partial, and precision
> has only been measured on small hand-checked samples. See [Limits](#limits). Feedback on false
> positives is the most useful thing you can send.

```text
$ python -m miglint scan .
db/migration/V7__orders.sql:2: error ML001 Data type of `orders.amount` changes from INT to DECIMAL(12,2). On MySQL this is only supported with ALGORITHM=COPY: the table is rebuilt and writes are blocked for the whole copy.
    fix: Run it with an online schema change tool (gh-ost, pt-online-schema-change) or in a maintenance window; or add `ALGORITHM=INPLACE, LOCK=NONE` so MySQL fails fast instead of locking.
    doc: https://dev.mysql.com/doc/refman/8.0/en/innodb-online-ddl-operations.html
db/migration/V7__orders.sql:5: warning ML003 Column `orders.total` is renamed to `total_amount`: the application version still running fails on every query that names the old column.
    fix: Add the new name, write to both, backfill, switch reads, then drop the old one in a later release (expand/contract).

miglint 0.1.0: 2 flyway; 2 migration units; dialect mysql; 1 error(s), 1 warning(s)
```

## Install and run

Python 3.10+. No dependencies, except `pyyaml` for YAML changelogs and for `.miglint.yml`.

```bash
git clone https://github.com/Miglint/miglint.git
cd miglint
pip install pyyaml
python -m miglint scan path/to/repo                 # human output
python -m miglint scan . --diff-base origin/main    # pull request mode: only lines added since that ref
python -m miglint scan . --format sarif             # also: json, github (workflow annotations)
python -m miglint rules                             # list the rules
```

Exit code is `1` when there is at least one `error` (`--fail-on error|warning|never`).

### GitHub Action

```yaml
# .github/workflows/miglint.yml
on: pull_request
jobs:
  miglint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0          # the base commit is needed for pull request mode
      - uses: Miglint/miglint@v0
```

Findings show up as annotations on the changed lines of the pull request. The whole migration
history is still replayed to know each column's current type; only findings on lines the pull
request adds are reported.

What the check prints for a pull request that adds `V7__orders.sql` (GitHub turns each line into an
annotation on the diff; the `error` fails the check, the `warning` does not):

```text
::error file=db/migration/V7__orders.sql,line=2,title=ML001::Data type of `orders.amount` changes from INT to DECIMAL(12,2). On MySQL this is only supported with ALGORITHM=COPY: the table is rebuilt and writes are blocked for the whole copy. Fix: Run it with an online schema change tool (gh-ost, pt-online-schema-change) or in a maintenance window; or add `ALGORITHM=INPLACE, LOCK=NONE` so MySQL fails fast instead of locking.
::warning file=db/migration/V7__orders.sql,line=5,title=ML003::Column `orders.total` is renamed to `total_amount`: the application version still running fails on every query that names the old column. Fix: Add the new name, write to both, backfill, switch reads, then drop the old one in a later release (expand/contract).
```


## Rules

| Id | What | Default |
|---|---|---|
| ML001 | **Blocking DDL on MySQL.** Column type change, `DROP PRIMARY KEY`, `CONVERT TO CHARACTER SET`, `FULLTEXT`/`SPATIAL` index, new `STORED` generated or `AUTO_INCREMENT` column, explicit `ALGORITHM=COPY` or `LOCK=SHARED/EXCLUSIVE`. As a warning: `ADD PRIMARY KEY`, and `VARCHAR` growth that may cross the 255-byte length-prefix boundary | error |
| ML002 | **Destructive change.** `DROP TABLE`, `DROP COLUMN`, `DROP DATABASE`, `TRUNCATE` | warning |
| ML003 | **Rename** of a table or column | warning |
| ML004 | **NOT NULL without a safe path.** New `NOT NULL` column with no default; existing column made `NOT NULL` with no backfill | warning |
| ML005 | **Unbounded data change.** `UPDATE` or `DELETE` with no `WHERE` | warning |
| ML900 | Malformed `miglint:ignore` directive | warning |

ML001 follows the official [MySQL 8.0 Online DDL Operations](https://dev.mysql.com/doc/refman/8.0/en/innodb-online-ddl-operations.html)
table. ML002 to ML005 are warnings by default because, without knowing how big a table is or how you
deploy, they are things to look at rather than things to block on. Change that per rule or per table
in the configuration.

What keeps the noise down:

- **Schema state.** Migrations are replayed in order, so `MODIFY status VARCHAR(20) NOT NULL DEFAULT 'X'`
  is silent when the type did not change, and `INT(11)` equals `INTEGER`.
- **New tables are free.** Nothing is reported on a table created in the same migration or changeSet,
  nor on the "create table, then add its primary key" pattern of generated baselines.
- **Explicit guard.** A statement that carries `LOCK=NONE` or `ALGORITHM=INSTANT` is not reported by
  ML001: MySQL refuses to run it rather than lock.
- **Not a migration, not checked.** `<rollback>` blocks, Flyway undo scripts, routine and trigger
  bodies, test directories, and changeSets restricted to another database (`dbms`, `preConditions`,
  or `context` used as a database selector).
- **One Flyway location per database.** `db/migration/mysql` and `db/migration/postgresql` are
  analysed separately; ML001 only runs on the MySQL ones.

## Configuration: `.miglint.yml`

Optional, in the directory you scan (or `--config path`).

```yaml
tables:
  orders: large        # ML001, ML004 and ML005 on this table become errors
  country: small       # ML001 and ML005 on this table are not reported
rules:
  ML002: error         # error | warning | off
```

Table size never changes ML002 and ML003: breaking the running version does not depend on row count.

## Silencing a finding

The directive needs the rule id **and** a reason. Without both it silences nothing and is reported
as ML900.

```sql
-- miglint:ignore ML002: column unused since 3.2, verified in production logs
ALTER TABLE orders DROP COLUMN legacy_code;
```

```xml
<changeSet id="42" author="ana">
    <comment>miglint:ignore ML003: table has no readers yet</comment>
    <renameTable oldTableName="tmp_import" newTableName="import_batch"/>
</changeSet>
```

Several rules: `miglint:ignore ML002, ML003: reason`. In SQL the comment goes on the line before the
statement or at the end of its last line. In Liquibase XML/YAML/JSON it goes in the changeSet
`comment`. Silenced findings are listed, with their reason, in the text output and under
`suppressed` in the JSON output. This syntax and that JSON field are meant to stay stable.

## Supported input

- Flyway versioned and repeatable SQL migrations (`V1__x.sql`, `R__x.sql`). Undo scripts are skipped.
- Liquibase changelogs in XML, YAML and JSON, and Liquibase formatted SQL.
- Raw `<sql>` and `sqlFile` inside changeSets go through the same SQL parser.

## How it compares

Checked in December 2026 against each project's own documentation, and for DB Guard by running it.
Things change; verify before you decide.

| | Reads Flyway and Liquibase XML/YAML as they are | MySQL lock analysis | Needs | Cost |
|---|---|---|---|---|
| **miglint** | Yes | Yes, small rule set | Nothing | Free, Apache 2.0 |
| [Atlas](https://atlasgo.io/versioned/lint) | Flyway through an import step; Liquibase XML/YAML not documented | Yes, broad | A dev database; lint is a paid feature | Paid |
| [Squawk](https://github.com/sbdchd/squawk) | Plain SQL | PostgreSQL only | Nothing | Free |
| [Liquibase policy checks](https://docs.liquibase.com/) | Liquibase, all formats | No lock checks | A commercial licence | Paid |
| [Bytebase SQL review](https://docs.bytebase.com/) | `.sql` files | Partial | A Bytebase server | Free tier |
| DB Guard | Yes, plus Flyway Java migrations | Yes, deeper than miglint | Nothing; a read-only connection improves it | Free, Apache 2.0 |

On DB Guard specifically, since it is the closest tool: it knows MySQL better than miglint does
(behaviour per server version, `ADD CHECK`, expression defaults) and can use real table sizes from a
read-only connection. Run offline on the same 22 open-source projects, it reported every `MODIFY` and
every `addNotNullConstraint` as a type change, stopped on three projects because of an XML 1.1
header, and does not report renames, dropped tables, `NOT NULL` without default or unbounded
`UPDATE`/`DELETE`. If your main concern is lock behaviour and you can give it a connection, try it.
miglint's angle is precision without a connection and the deploy-compatibility rules.

miglint is a fixed rule set, so the same migration always gets the same verdict. It is meant to run
next to an AI reviewer, not instead of one: the SARIF and JSON outputs are there to be consumed.

## Team (planned)

Everything in this repository is free and stays free: the CLI, the GitHub Action and every rule.

A paid Team layer for organizations is planned and **not built yet**. It is about governance across
many repositories, without ever holding a database credential:

- One policy for the whole organization instead of a `.miglint.yml` copied into every repository.
- `miglint:ignore` exceptions that need an approval, with a record of who approved what and why.
- Slack alerts when a risky migration is opened or an exception is approved.
- Real table sizes kept in sync from statistics you upload yourself.

Whether it gets built depends on the waitlist:
[join it here](https://miglint.help-miglint.workers.dev/#waitlist).

## Limits

- **Partial SQL parser.** Tokenizing is exact (comments, strings, `DELIMITER`, routine bodies), but
  only the statement shapes the rules need are parsed. Anything else is ignored, not guessed.
- **No table sizes** unless you give hints in `.miglint.yml`. A type change on a 100-row table is
  reported like one on a 100M-row table.
- **Liquibase include order is not followed.** Changelog files are processed in path order. When the
  previous definition of a column cannot be found, the finding is downgraded to a hedged warning.
- **Database-agnostic Liquibase changelogs are read as MySQL would read them**, even if your project
  only targets another database. Use `--dialect postgres` to switch ML001 off.
- **MySQL 8.0 behaviour only.** No per-version matrix, no MariaDB specifics, no `ADD CHECK`, no
  expression defaults, no column charset changes.
- **Pull request mode is line based** (`git diff`). File renames are not followed.
- **False negatives have not been measured.**
- No Flyway Java migrations.

## Development

```bash
python -m unittest discover -s tests
python -m miglint scan examples/flyway-mysql
```

Layout: `miglint/model.py` (shared intermediate representation), `sqlfront.py` and `liquibase.py`
(frontends), `rules.py` (rules, schema state, engine), `scan.py` (discovery, dialects, config),
`aggregate.py` (anonymous statistics over many repositories), `cli.py`.

## Licence

Apache License 2.0. See [LICENSE](LICENSE).
