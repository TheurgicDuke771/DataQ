# The `mssql` live lane on Babelfish

[Babelfish for PostgreSQL](https://babelfishpg.org) (Apache-2.0) speaks TDS and T-SQL. It stands
in for SQL Server on the SQL-login path, because SQL Server's own images are proprietary.

```bash
backend/tests/integration/babelfish/run.sh            # build once, start, seed, test, remove
backend/tests/integration/babelfish/run.sh -k tls     # extra arguments go to pytest
KEEP=1 backend/tests/integration/babelfish/run.sh     # leave the server running
```

The first run compiles PostgreSQL and the extensions from the upstream source release, which the
`Dockerfile` pins by checksum. It takes ten minutes or more. Later runs take under a minute.
`BABELFISH_PORT` changes the port from 11433. This is a local lane; CI does not run it.

Passwords, the CA and the cluster are new on every run and are deleted at the end.

## What a green run proves

- python-tds under DataQ's TLS validator: the handshake, the private CA, the hostname check, and
  refusal of the wrong CA and of the same server by IP.
- The connection adapter, catalog listing, column types and profile over a real TDS wire.
- Every SQL-capable check type by pushdown, with failing-row capture, custom SQL, the monitors and
  the aggregates, all through a login that holds only `db_datareader`.

## What it does not prove

These tests skip and need a cloud test instance: Entra service principals, the Fabric ODBC lane,
and a case-sensitive catalog.

Babelfish also differs from SQL Server. A result that depends on one of these says nothing about
SQL Server:

| Area | Babelfish 5.6 | SQL Server |
|---|---|---|
| Column names in `sys.columns`, and so in SQLAlchemy reflection | folded to lower case, so the compound-key check is given lower-case names | as created |
| `INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS` | missing; `entrypoint.sh` adds an empty view | present |
| `sys.system_views` | missing | present |
| `PERCENTILE_CONT … OVER ()` (the exact median) | unsupported, so not asserted | supported |
| A derived-table column with no name | accepted | error 8155 |
| `ORDER BY` in a derived table without `TOP` | accepted | error 1033 |
| A `datetime2` literal without seconds | rejected | accepted |
| `WAITFOR` (so the query time limit is not exercised) | unsupported | supported |
| Error numbers | its own | documented `Msg` numbers |
| Login | password inside TLS; no SCRAM | SQL login |

The two "accepted" rows matter most: SQL that SQL Server refuses can pass here.
