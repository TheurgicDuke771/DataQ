"""Seed a fresh Babelfish over TDS with the tables `test_mssql_live` documents, read by a
``db_datareader``-only login. Run by ``run.sh``, which sets the environment."""

from __future__ import annotations

import os
import time
from typing import Any

import pytds

from backend.app.datasources import mssql_tds

DATABASE = os.environ["DATAQ_MSSQL_LIVE_DATABASE"]

TABLES = """
CREATE TABLE dbo.Orders (
    OrderId int NOT NULL PRIMARY KEY, CustomerEmail nvarchar(200), Channel varchar(20),
    Amount decimal(12, 2), OrderTs datetime2, OrderTsTz datetimeoffset, OrderDate date,
    IsGift bit, Notes nvarchar(max));
INSERT dbo.Orders VALUES
    (1, 'a@x.io', 'web',   10.50,    '2026-09-20T10:00:00', '2026-09-20T10:00:00+05:30',
        '2026-09-20', 0, N'first'),
    (2, 'b@x.io', 'store', -3.00,    '2026-09-21T11:00:00', '2026-09-21T11:00:00+00:00',
        '2026-09-21', 1, N'ünïcode'),
    (3, NULL,     'web',   NULL, NULL, NULL, NULL, NULL, NULL),
    (4, 'b@x.io', 'phone', 99999.99, '2026-09-27T08:00:00', '2026-09-27T08:00:00-07:00',
        '2026-09-27', 0, N'');
CREATE TABLE dbo.Amounts (Amount decimal(9, 2), Blank float);
INSERT dbo.Amounts VALUES (10.50, NULL), (NULL, NULL), (20.50, NULL), (30.01, NULL),
    (-4.25, NULL), (7.00, NULL), (1.00, NULL);
CREATE TABLE dbo.AmountsEmpty (Amount decimal(9, 2));
"""


def _connect(database: str) -> Any:
    return pytds.connect(
        dsn=os.environ["DATAQ_MSSQL_LIVE_HOST"],
        port=int(os.environ["DATAQ_MSSQL_LIVE_PORT"]),
        database=database,
        user="babelfish_admin",
        password=os.environ["BABELFISH_PASSWORD"],
        cafile=os.environ["DATAQ_MSSQL_LIVE_CA_FILE"],
        validate_host=True,
        autocommit=True,
        login_timeout=3,
    )


def _connect_when_up(attempts: int = 15) -> Any:
    for attempt in range(attempts):
        try:
            return _connect("master")
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(1)
    raise AssertionError("unreachable")


def main() -> None:
    mssql_tds.install()
    reader = os.environ["DATAQ_MSSQL_LIVE_PASSWORD"]
    with _connect_when_up() as conn, conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DATABASE}")
        cur.execute(f"CREATE LOGIN dq_reader WITH PASSWORD = '{reader}'")
    with _connect(DATABASE) as conn, conn.cursor() as cur:
        for statement in TABLES.split(";\n"):
            if statement.strip():
                cur.execute(statement)
        cur.execute("CREATE USER dq_reader FOR LOGIN dq_reader")
        cur.execute("ALTER ROLE db_datareader ADD MEMBER dq_reader")
        cur.execute("SELECT @@VERSION")
        print(cur.fetchone()[0])


if __name__ == "__main__":
    main()
