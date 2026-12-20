# Datasources & checks

How to connect each datasource, point a suite at a target, and author each kind of check. For
the one-page grid of what runs where, see the [feature matrix](../reference/feature-matrix.md);
for every expectation type and its parameters, see the [Check types reference](../reference/check-types.md).

## Supported datasources

| Datasource | Connection fields | Credential |
|---|---|---|
| [Snowflake](#snowflake) | account, user, database, schema, warehouse, role | password or RSA key pair |
| [Unity Catalog (Databricks)](#unity-catalog-databricks) | workspace URL, SQL warehouse ID | personal access token |
| [ADLS Gen2](#adls-gen2) (flat files), incl. [Fabric OneLake](#onelake-fabric-lakehouse-files) | account URL, container | SAS token or Entra service principal |
| [AWS S3 and S3-compatible stores](#s3-compatible-object-stores) (flat files) | bucket, region, access key ID, optional endpoint URL | secret access key |
| [Google Cloud Storage](#google-cloud-storage) (flat files) | bucket, optional project ID and endpoint URL | service-account key file, or anonymous |
| [Apache Iceberg](#apache-iceberg) | catalog type (REST / SQL / Glue / Hive), catalog URI, warehouse, storage properties | storage credential, optional catalog password |
| [PostgreSQL](#postgresql) | host, port, database, user, TLS mode | password |
| [MySQL / MariaDB](#mysql-mariadb) | host, port, database, user, TLS mode | password |
| [Trino](#trino) (incl. Starburst) | host, port, catalog, user, TLS, optional CA bundle | password, JWT, or none |
| [SQL Server / Azure SQL / Synapse / Fabric SQL](#sql-server-azure-sql-fabric-t-sql) | host, port, database, driver lane | SQL login password or Entra client secret |
| [Amazon Athena](#amazon-athena) | region, access key ID, optional workgroup, results location, data catalog | secret access key |
| [Amazon Redshift](#amazon-redshift) | endpoint, port, database, user, TLS mode | password |
| [Google BigQuery](#google-bigquery) | project, optional dataset and location, bytes-billed cap | service-account key file |

Orchestration providers (ADF, Airflow, dbt) are connections too, but not datasources: see
[Orchestration](orchestration.md). An environment holds one ADF and one Airflow connection,
and one dbt connection per dbt project
([several dbt projects in one environment](orchestration.md#several-dbt-projects-in-one-environment)).

## Add a connection

Only the **Admin** workspace role can add, edit, delete or re-credential a connection
([ADR 0033](../adr/0033-workspace-roles-rbac.md)): connections hold credentials and every suite
runs on them. Members and Viewers see and reference connections, and Members can run **Test**
on a saved one.

Go to **Connections → Add connection**, pick the type, fill its fields and press **Test**.
Credentials go to the secret store (Azure Key Vault, AWS Secrets Manager or OpenBao), never to
the database.

### A connection is tested before it is saved

**Create** runs the same live test as **Test** and saves nothing if it fails; the form shows the
reason. The same applies when you edit a connection's settings or credential (a rename alone is
not tested) and when you **re-authenticate**: a new credential that does not work is refused and
the stored one stays.

If the test fails for a reason that does not mean the connection is wrong, an Admin can choose
**Create without testing** (or **Save without testing** / **Rotate without testing**). Typical
cases:

- the store is reachable from the workers but not from the API;
- an orchestrator is down while you register it;
- a new dbt project has not published `run_results.json` yet.

A connection saved this way shows credential health **Unknown**, and the audit log records the
skipped test. Over the API, send `skip_test: true` on create, update or re-auth (see the
[REST API](../reference/rest-api.md#connections)).

### Moving a connection to a new host

Changing a field that decides where the credential is sent requires entering the credential
again in the same save. The edit form asks for it; the API answers `422 credential_redirect`
until you include it. A stored credential is never sent to a destination the caller changed, so
an Admin who can rotate a credential still cannot read one by pointing the connection at a host
they control.

| Type | Fields that count as a move |
|---|---|
| Snowflake | `account` |
| Unity Catalog | `workspace_url` |
| ADLS Gen2 | `account_url`, `auth_type`, `tenant_id`, `client_id` |
| S3 | `endpoint_url` |
| GCS | `endpoint_url`, `auth_type` |
| Iceberg | `catalog_uri`, `warehouse`, `properties`, `secret_property` |
| PostgreSQL, MySQL, Redshift | `host`, `port` |
| Trino | `host`, `port`, `sslmode`, `ca_bundle`, `auth_type` |
| SQL Server | `host`, `port`, `auth_type`, `tenant_id`, `client_id`, `ca_bundle`, `driver` |
| Athena | `host`, `region`, `work_group`, `s3_staging_dir` |
| BigQuery | `endpoint_url`, `auth_type` |
| Airflow | `base_url` |
| dbt | `artifacts_uri`, `endpoint_url`, `account_url`, `auth_type`, `tenant_id`, `client_id` |

### Credential health

Each datasource connection shows whether its stored credential is still accepted, so an expired
or revoked one is visible without anyone pressing Test.

| State | Meaning |
|---|---|
| **Unknown** | Nothing has run, dry-run, profiled or tested against the connection yet. |
| **No credential needed** | The connection uses no credential (GCS `anonymous`, Trino `none`, an Iceberg catalog with no secret). |
| **Healthy** | The datasource accepted the credential the last time DataQ used it. |
| **Failing** | The datasource rejected the credential. Shows the number of consecutive rejections and a classified reason, never raw driver text. |

The signal comes from work DataQ already does, not from a periodic probe, so it costs nothing
and a connection nobody uses stays **Unknown**. Only credential rejections move it: a missing
grant, an unreachable host or a wrong table name show up as the run's failure reason instead. A
passing Test or re-authentication clears it at once; a credential rotated without testing resets
it to Unknown. Admins see every connection's credential health on the admin health view.
Orchestration connections report polling health instead.

The connection card also shows a **DQ score**: 0–100 over every check that evaluated in the
latest completed run of each suite on the connection, including suites you cannot open.

### Query time limit

Every query DataQ sends a SQL datasource is cancelled after `DATASOURCE_QUERY_TIMEOUT_S`
(default 1800 seconds), or sooner if the datasource sets a lower limit. The check then reports
that it hit the limit rather than a driver error. Narrow the check or the target, or raise the
setting.

## Datasources

### Snowflake

- **Fields:** account, user, database, schema (where an unqualified target resolves),
  warehouse and **role**. The role is required for every connection.
- **Auth:** **password**, or **key pair**: paste the PEM private key, and fill **Key passphrase**
  if the key is encrypted. Key and passphrase are stored as one secret and rotate together with
  **Re-auth**.
- **Checks run in Snowflake.** Expectations, monitors and custom SQL are queries; no rows reach
  the worker, so a Snowflake target takes no sampling block.
- **Snowflake DMF.** Testing or re-authenticating the connection also checks whether Data Metric
  Functions are available (Enterprise Edition plus the grant) and lists the custom DMFs the role
  can use. The check reads no rows: it asks Snowflake to `EXPLAIN` a DMF call over a table the
  role can already see. If the role sees no table, the connection shows "couldn't determine".
  See [Snowflake DMF](#snowflake-dmf-adr-0036).
- **Inventory sync** (on by default) lists the connection database's tables and views daily.
  Warehouse-native lineage is read from `OBJECT_DEPENDENCIES`, and on Enterprise from
  `ACCESS_HISTORY` and `GET_LINEAGE` (see [Orchestration](orchestration.md#lineage-from-the-warehouse-the-warehouselineageprovider-seam)).

### Unity Catalog (Databricks)

- **Fields:** the workspace URL, the SQL warehouse ID, and a personal access token as the
  secret. A target is `catalog.schema.table`.
- **Checks push down to the SQL warehouse** by default: the warehouse evaluates the common
  expectation types and the worker never holds the table. The type checks
  (`to_be_of_type`, `in_type_list`), the date-format and JSON checks, and any suite with a
  sampling block read the target into a DataFrame instead, under the
  [scan cap](#very-large-targets-sampling-and-the-scan-cap). Setting `UC_SQL_PUSHDOWN=false` on
  the worker sends every check down the DataFrame path.
- **Grants:** `SELECT` on the tables you check. Inventory sync and browsing read
  `system.information_schema`, and warehouse lineage reads `system.access.table_lineage` and
  `column_lineage`; grant `SELECT` on those for the token's principal.
- **Databricks DQX** needs workspace-file and serverless-job permissions, and an optional
  **DQX checkpoint volume** for stream mode. See [Databricks DQX](#databricks-dqx-adr-0036).
- **A stopped warehouse** is started by the first connection. Each request to the workspace
  waits up to 10 minutes for it, retrying while the warehouse answers that it is starting: a
  serverless warehouse usually answers within seconds, a pro or classic one in about 5 minutes.
  A workspace host that does not resolve, such as a mistyped workspace URL or a deleted
  workspace, fails at once with a reason that says so. Behind an HTTPS proxy, only the proxy
  resolves the host, so that case waits out the retries instead.

### ADLS Gen2

Two auth modes:

- **SAS token** (the default).
- **Entra service principal:** the **Tenant ID** and **Client ID**, with the app's client secret
  as the credential. The principal needs a *data* role on the container, such as *Storage Blob
  Data Reader*. **Test** lists one entry to prove it, because the container call alone also
  succeeds for a principal that holds only the control-plane *Contributor* role.

DataQ cannot read a client secret's expiry (it lives in Entra ID), so the card says **expiry
not visible**; re-authenticate before it lapses. A wrong or expired secret is recorded as a
rejected credential; a wrong tenant or client ID, or a missing data role, as a configuration or
permission problem.

### OneLake (Fabric lakehouse files)

An **ADLS Gen2** connection reads a Fabric lakehouse's `Files/` area, with every flat-file check,
monitor, the profiler, browsing and batch targets. There is no separate connection type.

| Field | Value |
|---|---|
| Account URL | `https://onelake.blob.fabric.microsoft.com` |
| Container | the Fabric **workspace** name or ID |
| Auth type | **Service principal** (OneLake does not accept a stored SAS) |
| Run target path | `<lakehouse>.Lakehouse/Files/<folder>/<file>` |

In Fabric, enable the tenant setting *Service principals can use Fabric APIs* and add the
principal to the workspace (Viewer is enough). OneLake reports a workspace the principal cannot
see as **not found**, so a "path does not exist" error on a correct name usually means a missing
workspace role. A batch prefix must reach inside an item (`<lakehouse>.Lakehouse/Files/...`);
**Browse** can start at the workspace root. Only public-cloud Entra ID
(`login.microsoftonline.com`) is supported.

### Amazon S3 and S3-compatible stores {#s3-compatible-object-stores}

Leave **Endpoint URL** blank to address AWS. Set it to reach any store that speaks the S3 API
(MinIO, Ceph/RadosGW, Cloudflare R2, Wasabi, Backblaze B2, SeaweedFS, an on-prem gateway); the
same checks and monitors work unchanged.

- **Endpoint URL:** the full base URL with scheme, e.g. `https://minio.example.com:9000`. It must
  not embed a credential (`https://key:secret@host`); connection config is stored in plain text,
  so that is refused at save time.
- **Addressing style:** `auto` (default), `path` or `virtual`. `auto` uses path addressing when
  an endpoint is set (MinIO and SeaweedFS need it) and AWS's default otherwise.
- **Region** is required even where the store ignores it; `us-east-1` is the usual filler.
- An `http://` endpoint is accepted, but object bytes and signatures then travel in clear text.
- The worker's own AWS SDK configuration applies to whatever the connection does not set: an
  AWS config file on the worker can add S3 settings, and with **Endpoint URL** blank an
  `AWS_ENDPOINT_URL` or `AWS_ENDPOINT_URL_S3` variable redirects the connection. Keep those
  unset unless every S3 connection should get them.

**Asset identity.** Without an endpoint the asset namespace is `s3://{bucket}`. With one it is
`s3://{host[:port]}/{bucket}`, so two stores that share a bucket name stay separate assets
([ADR 0040](../adr/0040-warehouse-inventory-sync-table-enumeration-seam.md) §6).

A **dbt** orchestration connection whose `artifacts_uri` is `s3://…` takes the same two fields.

### Google Cloud Storage

The third object store, on the same flat-file runner as ADLS Gen2 and S3.

- **Bucket:** the bucket name. A target is a path inside it or a batch pattern.
- **Auth:** a **service-account key** (the JSON key file, pasted whole) or **anonymous** for a
  public bucket. DataQ requests the read-only Cloud Storage scope. Grant
  `roles/storage.objectViewer` on the bucket; the connection test is a one-object listing so
  that this role is enough. Workload identity and other keyless auth are not supported.
- **Project ID** (optional): the project billed for reads of a Requester Pays bucket.
- **Endpoint URL** (optional): an emulator such as `fake-gcs-server` or a GCS-compatible
  endpoint. It must not embed a credential.

Arrival-time freshness uses the object's creation time, so a metadata-only edit does not make a
stale file look fresh. The asset namespace is `gs://{bucket}`, or `gs://{host[:port]}/{bucket}`
with an endpoint.

GCS has been verified against `fake-gcs-server` only, not against Google Cloud. A connection
test and a dry-run show within seconds whether a real bucket works.

### Apache Iceberg

DataQ reads Iceberg tables natively with `pyiceberg`, straight from object storage, with no query
engine in front ([ADR 0030](../adr/0030-iceberg-native-read-path.md)). A target is
`namespace.table`.

- **Catalog:** `rest`, `sql`, `glue` or `hive`. REST, SQL and Hive need a **catalog URI**; it must
  not embed a password (put a catalog password in the secret store and name it in
  `catalog_secret_name`).
- **Storage:** `warehouse` and storage `properties` (endpoint, access key ID, region). The stored
  credential is written into the property named by `secret_property`, e.g.
  `s3.secret-access-key`. A catalog that vends credentials needs neither.
- **Test** lists the catalog's namespaces and loads the first table it finds, which reads that
  table's metadata file with the storage credential, so a wrong storage credential fails the
  test. On a catalog with no tables, only the catalog itself is checked.
- **Unity Catalog's Iceberg REST endpoint** (`/api/2.1/unity-catalog/iceberg-rest`) also serves
  Delta UniForm tables. Reading their data files needs Unity Catalog to vend storage
  credentials: the metastore must allow external data access and the principal needs
  `EXTERNAL USE SCHEMA`.
- An Iceberg table registered in Snowflake or Unity Catalog can also be checked through that
  connection.

**On an S3-compatible store** (MinIO, R2, Ceph) set `s3.endpoint`, `s3.access-key-id` and
`s3.path-style-access=true`, with `secret_property: s3.secret-access-key`. If reads fail with
`ACCESS_DENIED` while the store accepts the key elsewhere, add `s3.region` (e.g. `us-east-1`):
pyarrow signs requests with a region, and some stores check it.

### PostgreSQL

Any PostgreSQL server, self-hosted or managed. It is the first engine on DataQ's generic SQL
base ([ADR 0045](../adr/0045-engine-generic-sql-datasource-base.md)), which the other SQL engines
below share.

- **Fields:** host (a bare hostname or IP), port (default 5432), database, user, optional default
  schema (default `public`), and the password as the secret.
- **TLS:** `require` by default. `verify-ca` and `verify-full` also check the certificate against
  the system trust store. `disable` must be chosen explicitly; libpq's `prefer`, which falls back
  to plain text, is not offered.
- **Read only.** Every session sets `default_transaction_read_only`, so the server refuses writes.
  Give DataQ its own role anyway:

  ```sql
  CREATE ROLE dataq_reader LOGIN PASSWORD '…';
  GRANT CONNECT ON DATABASE shop TO dataq_reader;
  GRANT USAGE ON SCHEMA sales TO dataq_reader;
  GRANT SELECT ON ALL TABLES IN SCHEMA sales TO dataq_reader;
  ```

- **Name resolution.** Each session's `search_path` is `pg_catalog`, the target's schema, then
  `public`, so unqualified names in custom SQL resolve in the table's schema and extensions in
  `public` still work. `pg_catalog` comes first so a function planted in a checked schema cannot
  override a built-in. Do not give untrusted roles `CREATE` on schemas DataQ checks.
- **Names longer than 63 characters** are refused when the suite is saved, because PostgreSQL
  would truncate them and could resolve a different object.
- **Profiler:** min/max is reported as unavailable for types with no ordering (`boolean`,
  `json`/`jsonb`, `uuid`, geometric), and distinct count / top values for types with no equality
  (`json`, `xml`, geometric). A domain is judged by its base type, an array by its element type.
- **Inventory sync** lists tables, views, materialized views and foreign tables the user can
  `SELECT` in schemas it has `USAGE` on; partitions are left out.

### MySQL / MariaDB

Any MySQL 8 or MariaDB 10.6+ server, through the MIT-licensed PyMySQL driver.

- **Fields:** host, port (default 3306), database, user, password. A MySQL schema is a database,
  so a target's optional schema names another database.
- **TLS:** the same modes as PostgreSQL, `require` by default. `require` refuses a server without
  TLS; `verify-*` checks the certificate against the system trust store, so MySQL's
  self-generated certificate fails them.
- **Read only, UTC.** Every session runs `SET SESSION TRANSACTION READ ONLY` and
  `time_zone = '+00:00'`, so `TIMESTAMP` values come back in UTC (`DATETIME` is read as UTC).
- **Uniqueness stays read-only.** DataQ counts *Column values unique* itself, in the read-only
  session, so the login needs only `SELECT` and `SHOW VIEW`. The one exception is a uniqueness
  check with options other than `column` and `mostly`, such as a `row_condition`: GX evaluates it
  by copying the column into session temporary tables, which a read-only transaction refuses, so
  it runs on its own session without the read-only setting and needs `CREATE TEMPORARY TABLES`.
  No SQL you wrote runs there.

  ```sql
  CREATE USER 'dataq_reader'@'%' IDENTIFIED BY '…';
  GRANT SELECT, SHOW VIEW ON shop.* TO 'dataq_reader'@'%';
  -- only for uniqueness checks with a row_condition:
  GRANT CREATE TEMPORARY TABLES ON shop.* TO 'dataq_reader'@'%';
  ```

- **Collation decides equality.** Under the default case-insensitive collation, `'a'` and `'A'`
  are duplicates. Table and database names are case-sensitive on a Linux server; type them as the
  server shows them.
- **Types:** `BOOLEAN` is `TINYINT(1)`; MariaDB's `JSON` is `LONGTEXT`, which schema drift reports.
- **No median** in the aggregate monitor (only an approximate percentile exists).

### Trino

Any Trino cluster, including Starburst, and through it every store the cluster federates (Hive,
Iceberg, Delta, PostgreSQL, MySQL, Kafka and others).

- **Fields:** host, port (default 443, or 8080 with TLS disabled), **catalog**, user, optional
  default schema (default `default`), auth type and secret. A connection reads one catalog, so a
  target is `schema.table` and its asset is `catalog.schema.table`.
- **Auth:** `password` (sent as HTTP basic), `jwt` (DataQ shows the token's expiry; rotate with
  **Re-authenticate** before then) or `none`. A password or token is only ever sent over TLS;
  `password`/`jwt` with TLS disabled is refused at save time.
- **TLS:** `verify-full` by default, or `disable`. For a private CA, paste its PEM into **CA
  bundle**; it replaces the system trust store for this connection and must be a well-formed CA
  certificate with a `keyUsage` extension.
- **Not read-only at the session.** Trino has no client read-only switch. Custom SQL still passes
  DataQ's validator, but the guarantee is the Trino user's access control. For example, with
  file-based rules:

  ```json
  {
    "catalogs": [{"user": "dataq_reader", "catalog": "hive", "allow": "read-only"}],
    "tables": [{"user": "dataq_reader", "schema": "sales", "privileges": ["SELECT"]}]
  }
  ```

- **Names are lower case.** Trino folds every identifier, so catalog, schema and table must be
  typed in lower case (mixed case is refused at save). For a connector over mixed-case names
  (PostgreSQL, MySQL), enable its `case-insensitive-name-matching`. Column names fold like any
  other.
- **Sessions run in UTC**; comparisons are byte-wise (`'a'` ≠ `'A'`).
- **Cost:** every check is a query on the cluster; a full scan of a large Hive table is a full
  scan.
- **Profiler:** min/max, distinct count and top values are unavailable for `json`, `map`, types
  that contain them, and the sketch and geometry types.
- **No median** in the aggregate monitor.

### Amazon Athena

Serverless SQL over S3 through the AWS Glue catalog.

- **Fields:** **region** (the endpoint follows from it), IAM **access key ID** with the **secret
  access key** as the secret, and optionally a **workgroup** (default `primary`), a
  **query-results location** (`s3://bucket/prefix/`, needed unless the workgroup sets one), a
  **data catalog** (default `awsdatacatalog`) and a default database. A Glue database is the
  schema, so a target is `database.table` and its asset is `catalog.database.table`.
- **Every check is a billed query**, with Athena's per-query minimum, and takes seconds. That
  includes monitors, profiling, browsing and inventory sync. Prefer Parquet or ORC and
  partitioned tables.
- **Not read-only at the session; the IAM policy is the guarantee.** Give DataQ a principal that
  can only read:

  ```json
  {
    "Statement": [
      {"Effect": "Allow", "Resource": "*", "Action": ["athena:StartQueryExecution",
        "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution",
        "athena:GetWorkGroup", "glue:GetDatabase", "glue:GetDatabases", "glue:GetTable",
        "glue:GetTables", "glue:GetPartitions"]},
      {"Effect": "Allow", "Action": ["s3:GetBucketLocation", "s3:ListBucket"],
       "Resource": "arn:aws:s3:::your-bucket"},
      {"Effect": "Allow", "Action": ["s3:GetObject"],
       "Resource": "arn:aws:s3:::your-bucket/your-data/*"},
      {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
       "Resource": "arn:aws:s3:::your-bucket/athena-results/*"}
    ]
  }
  ```

- **Names are lower case** (Glue folds them; mixed case is refused at save).
- **No median** in the aggregate monitor.

### Amazon Redshift

Provisioned clusters and Redshift Serverless workgroups. Redshift speaks the PostgreSQL protocol
and behaves like the PostgreSQL connection in most respects.

- **Fields:** endpoint host (without `:5439/dev`), port (default 5439), database, a database user,
  optional default schema (default `public`), and the password as the secret. IAM authentication
  is not supported.
- **TLS:** `require` by default; every TLS mode checks the certificate chain against Amazon's
  CAs, and `verify-full` also checks the hostname.
- **Read only.** As on PostgreSQL, every session sets `default_transaction_read_only`.

  ```sql
  CREATE USER dataq_reader PASSWORD '…';
  GRANT USAGE ON SCHEMA sales TO dataq_reader;
  GRANT SELECT ON ALL TABLES IN SCHEMA sales TO dataq_reader;
  ALTER DEFAULT PRIVILEGES IN SCHEMA sales GRANT SELECT ON TABLES TO dataq_reader;
  ```

- **Names are lower case.** A cluster with `enable_case_sensitive_identifier` is not supported.
- **Views:** late-binding views work everywhere. A materialized view is listed as a view when you
  browse, because Redshift's catalog cannot tell them apart in one query.
- **Profiler:** min/max is unavailable for `BOOLEAN`, `SUPER`, `GEOMETRY`, `GEOGRAPHY` and
  `HLLSKETCH`; distinct count and top values for the spatial and sketch types.

### Google BigQuery

Google's serverless warehouse, through the `sqlalchemy-bigquery` dialect.

- **Fields:** **project ID** (where query jobs run and are billed), optional **default dataset**,
  optional **location** (`US`, `EU` or a region), **maximum bytes billed** per query, and the
  service account's JSON key file as the secret. A dataset is the schema, so a target is
  `dataset.table` and its asset is `project.dataset.table`. An optional endpoint URL points at an
  emulator. Keyless auth is not supported.
- **Every query is capped.** Each query DataQ runs carries the connection's
  `maximum_bytes_billed` (default **10 GiB**, minimum 10 MiB). A query that would bill more is
  refused before it runs and is not charged; the result names the cap. On capacity (slot)
  pricing the cap does not bound cost. Browsing, inventory sync, column lists and schema drift
  use the free metadata API, not queries.
- **Not read-only at the session; IAM roles are the guarantee.** Grant only
  `roles/bigquery.dataViewer` on the datasets (or project) and `roles/bigquery.jobUser` on the
  project.
- **Names are case-sensitive** and must be plain identifiers. A name with `$` (a partition
  decorator) is refused at save.
- **Profiler:** min/max, distinct count and top values are unavailable for `STRUCT`, `ARRAY`,
  `GEOGRAPHY`, `JSON` and `RANGE` columns.
- **No median** in the aggregate monitor: the exact percentile is a window function that sends
  the whole table to one worker. Use the mean, or custom SQL with `APPROX_QUANTILES`.
- **Freshness on a `DATETIME`** column reads it as UTC; prefer `TIMESTAMP`.
- **Schema drift** compares full types (struct fields, array element, length, precision);
  `INTEGER` and `INT64` read the same; a `NULLABLE` / `REQUIRED` change is not reported.

BigQuery was verified once against a real Google Cloud project in December 2026 (a sandbox,
with no billing account); the opt-in integration lane runs against
`goccy/bigquery-emulator`. The live run covered the connection test, catalog browsing, the
profiler on `STRUCT` and `ARRAY` columns, column checks, freshness on `TIMESTAMP` and `DATETIME`,
volume, aggregate, schema drift, custom SQL, mixed-case names, the byte cap refusing a query, and
a `dataViewer` + `jobUser` identity being refused DDL. Billing was not exercised: neither
on-demand charges (so not that a refused query costs nothing) nor capacity (slot) pricing.

### SQL Server / Azure SQL / Fabric (T-SQL)

One connection type (`mssql`) for SQL Server, Azure SQL Database, Synapse dedicated pools and
Microsoft Fabric SQL endpoints (Warehouse, Lakehouse SQL analytics endpoint, SQL database in
Fabric). The driver choices are in [ADR 0044](../adr/0044-mssql-tds-driver-and-entra-auth.md).

- **Fields:** host (a bare hostname; connect to a named instance by its port), port (default
  1433), database, optional default schema (default `dbo`), and an auth mode:
    - **SQL login:** user, with the password as the secret.
    - **Entra service principal:** `tenant_id` and `client_id`, with the client secret as the
      secret. DataQ gets a token from Entra ID; the secret never goes to the database server.
      Create the user in the database (`CREATE USER [app-name] FROM EXTERNAL PROVIDER`).
      Managed identity and certificate credentials are not supported.
- **TLS is always on and verified.** The certificate must chain to a trusted CA (the public roots
  DataQ ships, or a private CA you paste in) and match the hostname, so connecting by IP fails.
  The shipped driver speaks TLS 1.2; TDS 8 strict encryption is not supported.
- **Not read-only at the session** (TDS has no such setting). The guards are the custom-SQL
  validator, which also refuses `OPENQUERY`, `OPENROWSET`, `BULK`, `DBCC`, `WAITFOR`,
  `BACKUP`/`RESTORE` and similar, and a read-only login:

  ```sql
  CREATE USER dataq_reader FOR LOGIN dataq_reader;   -- or FROM EXTERNAL PROVIDER for Entra
  ALTER ROLE db_datareader ADD MEMBER dataq_reader;
  ```

- **Driver lanes** (`driver`):
    - **`python-tds`** (default): pure Python, MIT-licensed, shipped. SQL Server, Azure SQL and
      Synapse.
    - **`odbc`**: Microsoft ODBC Driver 18 through `pyodbc`, which DataQ does not ship (its
      licence does not allow redistribution). Build your own image on DataQ's:

      ```dockerfile
      FROM ghcr.io/theurgicduke771/dataq-backend:latest
      USER root
      RUN apt-get update && ACCEPT_EULA=Y apt-get install -y --no-install-recommends \
            msodbcsql18 unixodbc && pip install pyodbc && rm -rf /var/lib/apt/lists/*
      USER 10001
      ```

      (add Microsoft's apt repository first). Set `driver: odbc`; `odbc_driver` names a different
      installed driver. If the driver is missing, **Test** says so. DataQ's CI does not build or
      test this lane.
- **Fabric SQL endpoints need the `odbc` lane.** Fabric rejects the routed login from
  `python-tds`, and Test and runs say so. Fabric accepts Entra ID only: enable the tenant setting
  *Service principals can use Fabric APIs* and give the principal a workspace role. On a Fabric
  endpoint, seven types are refused because GX evaluates them through a temporary table Fabric
  does not support: *Column values unique*, *Compound columns unique*, *Values unique within
  each row*, *Column A greater than column B*, *Column A equals column B*, *Column pair in set*
  and *Columns sum to a total*. Use custom SQL, e.g.
  `SELECT id FROM {batch} GROUP BY id HAVING COUNT(*) > 1`.
- **No regex:** T-SQL has no regex operator GX can use, so the four regex types are refused. Use
  custom SQL with `LIKE` or `PATINDEX`. Length checks use `LEN`, which ignores trailing spaces.
- **Freshness** reads `datetimeoffset` with its offset, `datetime2`/`datetime` as UTC and `date`
  as midnight UTC.
- **Profiler:** min/max is unavailable for `bit`, `xml`, spatial, `text`/`ntext`/`image`, `json`
  and `vector`; distinct count and top values for all of those except `bit`.
- **Names** follow the database's catalog collation; on a case-sensitive one (a Fabric Warehouse
  by default) type them exactly.
- **Comparison queries** are read as a derived table: name every computed column, and write a
  `WITH` clause as a subquery (a query starting with `WITH` is refused).
- **No column tags:** DataQ does not read `sys.sensitivity_classifications`.
- **Slow first login:** a paused Azure SQL serverless database or an idle Fabric endpoint can take
  up to a minute to log in. Runs wait; Test gives up after 10 seconds, so test again.
- **Latency:** the shipped driver makes one network round trip per query, so a run far from the
  database is dominated by latency.

### Column tags

Warehouse column tags (sensitivity classifications) are read from Snowflake and Unity Catalog
only. On every other datasource, which columns are sensitive comes from the suite's column
policy and DataQ's own classifier.

### Identifier casing

Type a name exactly as the column dropdown or **Browse** shows it. An all-lower-case name is sent
unquoted and folds as the engine folds it; any other name is quoted with the engine's quote
character, in every part of the target and in every SQL path (checks, monitors, profiler).

- Snowflake stores unquoted names in upper case, so `ORDER_TS` as listed is right; a column
  created as `"Amount"` is reachable only as `Amount`.
- PostgreSQL folds to lower case; `CustomerId` created quoted is quoted and matched exactly.
- Trino, Athena and Redshift need lower-case names; BigQuery is case-sensitive; SQL Server and
  MySQL follow their collation (see each section above).

Names must be plain identifiers (letters, digits, `_` and `$`, not starting with a digit). A
name with spaces, dots or other characters is refused when you save; alias the column in a view
and check the view. A lower-case reserved word used as a table, schema or column name (`order`)
is quoted for you on every engine except Snowflake. Snowflake stores unquoted names in upper
case, so a check on a table or column named with a reserved word can fail there when it runs;
alias it in a view.

## Run targets

A suite points at one target: a table (`schema.table`, or `catalog.schema.table` on Unity
Catalog), an Iceberg `namespace.table`, or a flat file or batch pattern.

### Browsing for a run target

The suite form has a picker beside the target fields on every datasource; typing still works.

| Datasource | Button | Levels |
|---|---|---|
| Unity Catalog | **Browse catalog…** | catalog → schema → table (from `system.information_schema`; `system`, `samples` and `__databricks_internal` are hidden) |
| Snowflake | **Browse schemas…** | schema → table, in the connection's database |
| PostgreSQL, MySQL/MariaDB, Trino, SQL Server, Redshift | **Browse schemas…** | schema → table, in the connection's database or catalog |
| Athena | **Browse schemas…** | Glue database → table (each listing is a billed query) |
| BigQuery | **Browse schemas…** | dataset → table (free metadata API) |
| Iceberg | **Browse schemas…** | namespace → table (top-level namespaces only; type a nested one) |
| ADLS Gen2, S3, GCS | **Browse files…** / **Browse folders…** | folders → file (single file), or the folder for a batch prefix |

Listings show only what the connection's credential can see, so an empty level means "nothing
visible", not "nothing exists". Anything that is not a plain table is tagged **View**,
**Materialized view**, **Dynamic table** (Snowflake) or **Streaming table** (Unity Catalog); a
monitor on a plain view re-runs the view's query each time. Each level returns up to 200 names
and says when there are more; type the name in that case. A name DataQ cannot target is listed
but not pickable.

Browsing uses the stored credential, so it needs the **Member** role. Only names, sizes and
timestamps come back. The API equivalents are `GET /connections/{id}/browse/catalog` and
`GET /connections/{id}/browse/files`.

### Flat-file targets: one file or a batch

- **Single file:** a path inside the container or bucket, e.g. `landing/orders.csv`.
- **Batch pattern:** an optional **prefix** that scopes the listing, a **filename pattern** that
  is a regular expression matched against each object path, and a **strategy**:
    - **Latest** picks the match with the greatest value of the pattern's first capture group,
      e.g. `orders_(\d{8})\.csv` picks the newest date. With no capture group it picks the most
      recently modified match.
    - **Specific** picks the match whose capture group equals the **batch key** you give.

The suite form previews which file the pattern resolves to. A pattern is at most 200 characters,
and nested quantifiers such as `(a+)+` are refused. A prefix that lists more than 500,000 objects
fails; narrow it. Monitors and checks run over the one resolved file.

### Flat files: formats and CSV delimiters

Flat-file connections read `.csv`, `.parquet`/`.pq`, and JSON as `.jsonl`/`.ndjson`/`.json`. A
target's **File format** decides how every read treats the file, so a key such as `orders.dat`
works once you pick its format; **Infer from extension** uses the extension.

The CSV delimiter is detected per file from its header: comma, semicolon, tab or pipe. Anything
else, or a file it cannot decide on, is read as comma-separated. If the column dropdown offers a
single long name like `id;email;amount`, the separator was not recognised; convert the file to
one of the four separators or to Parquet.

#### JSON files

Two shapes are read, told apart by the first character whatever the extension:

- **JSON Lines** (one object per line). Prefer it: it streams, so sampling and counting never
  hold the file.
- **A top-level array of objects**, compact or pretty-printed.

Each object is a row and each key a column. Refused, with a message that names the problem:

- **Nested values** (an object or array in a column). Flatten upstream (`address_city`). A volume
  monitor still counts such a file.
- **A column whose type changes** between rows. `null` is fine anywhere, and integers mixed with
  decimals read as decimals.
- An array of non-objects, a repeated key, a pretty-printed object in a `.jsonl` file, or text
  that is not UTF-8.

Numbers read as `int64` or `double`, `true`/`false` as `bool`, and every string as a string,
including ISO timestamps; freshness parses timestamp strings as it does for CSV. A number too
large for 64 bits loses precision; send large identifiers as strings.

Sampling, column listing, the profiler and schema drift type a JSON file from its **first
1 MiB**. A sampled run refuses a file whose later rows disagree with that (a field that first
appears later, a column that is null early); turn sampling off or make the first rows
representative.

### Flat files: a file overwritten while it is read

Many flat-file reads fetch the object in several byte-range requests: a Parquet read takes the
footer, then the column chunks it needs; row counts, sampling, column listing and the profiler
walk a CSV or JSON file in windows. Each of those requests is conditional on the version the
read started on, the ETag on S3 and ADLS and the generation on Google Cloud Storage. If a
pipeline overwrites the file part-way through, the store refuses the next request and the run
or monitor fails with *"… changed while it was being read … re-run once the file has settled"*,
rather than reporting a result computed from two versions of the file. A read that downloads the
whole file does so in one request and is not affected.

A store that reports no ETag or generation cannot be pinned, and only the length is left to
check: most reads fail the same way when a range comes back shorter than the size the read
started with, and an overwrite that keeps the size goes unnoticed. MinIO and Azurite report ETags
and honour the condition.

### Very large targets: sampling and the scan cap

Snowflake and the generic SQL engines never load rows into the worker. Unity Catalog pushes the
common types down too (see [Unity Catalog](#unity-catalog-databricks)). The DataFrame paths
(flat files, Iceberg, and the Unity Catalog checks that need a frame) hold the target in worker
memory, so two guards apply.

**A scan cap, on by default.** Before materialising anything, a run checks the file size (flat
files), the table's `COUNT(*)` (Unity Catalog) or the snapshot's row count from metadata
(Iceberg). Over the cap the run fails with a message naming the target, both numbers and what
to do. Defaults: 128 MiB and 1.5 million rows, and 3 million rows for Iceberg, sized for a 2 GiB
worker. Operators change them with `RUN_MAX_SCAN_BYTES`, `RUN_MAX_SCAN_ROWS` and
`RUN_MAX_SCAN_ROWS_ICEBERG` on the worker.

Rows alone do not say how much memory a table needs: a table of long text columns can exhaust
the worker at half the row cap. So Unity Catalog and Iceberg also estimate the frame's memory
from the column types, sampling the text columns' widths, and refuse a frame estimated over
1.25 GiB (`RUN_MAX_FRAME_BYTES`). The message gives the estimate, the rows, the bytes per row
and the cap. On Iceberg this applies to the expectations' read; monitors that fall back to a
scan read one column and keep the row cap alone.

**Sampling, per suite.** Add a `sampling` block to the run target of a flat-file, Unity
Catalog or Iceberg suite and checks run on a bounded sample:

```json
{ "path": "landing/orders.csv",
  "sampling": { "strategy": "head", "rows": 100000 } }
```

- `head`: the first N rows. Cheapest, but not representative (files are usually ordered by load
  time). Good for a smoke check, not for a uniqueness claim.
- `random`: N rows drawn uniformly. Add `"seed": <int>` to make runs reproducible. On Unity
  Catalog a seeded sample is pushed down as `TABLESAMPLE (p PERCENT) REPEATABLE (seed)`.

On Iceberg the sample is read one data file at a time, in the order the scan plans them: `head`
stops once it has N rows, and `random` reads every file once and keeps a uniform draw. The worker
holds the sample plus one data file, so the frame cap prices exactly that: N rows plus the
largest file's rows, at the table's bytes per row. Monitors are never sampled; a freshness,
volume or aggregate monitor that has to scan still reads the whole snapshot under the row cap.

Sampling replaces the scan cap for that suite. Every result says whether it was sampled, per
check, and a sample larger than the data is reported as a complete read.

Refused rather than silently wrong:

- A sampling block on any other datasource; those run by pushdown, so it would change nothing.
- Sampling a **freshness** monitor: the `MAX` of a sample is older than the real one.
- **Table row-count expectations** on a sampled suite: they would measure the sample. Use a
  volume monitor, which counts the whole dataset.
- Sampling a **comparison** check's source: two independent samples would share few keys. Use
  `COMPARISON_MAX_ROWS` and a query filter instead
  ([ADR 0015](../adr/0015-two-connection-comparison-check-model.md)).

## Author a check

Open a suite and choose **Add check**. Pick a **category**, then the type, then fill its fields.
**Dry-run** previews pass/fail against live data without storing anything (expectations,
aggregate, schema-drift, anomaly and PII-drift checks; not freshness, volume, comparison or DQX
checks), and the **column
profiler** (nulls, distinct count, min/max, top values) helps place thresholds. On a
**freshness** check in a suite a pipeline triggers, the editor also shows how often that
pipeline lands and offers a fail threshold: its longest gap between successful runs plus 25%.

Categories: *Column values*, *Table shape*, *Freshness*, *Volume*, *Aggregate*, *Schema*,
*Anomaly*, *Privacy* (PII drift), *Custom SQL*, *Comparison*, plus *Snowflake DMF* on Snowflake
and *Databricks DQX* on Unity Catalog. A category is offered only where it can run (see the
[feature matrix](../reference/feature-matrix.md)).

**Sensitive values in a check.** Once a column is marked sensitive (by the suite's column policy
or a warehouse tag), the values of that column in any check's configuration (accepted values,
value pairs, regexes and LIKE patterns, the bounds of a range check, an aggregate on `min` or
`max`) read as `<redacted>` in the editor, version history, export, API and MCP. The check keeps
running with the real values. Bounds that are counts or lengths stay visible. Saving without
touching the withheld values keeps them; to change them, enter them again. An export holding
withheld values cannot be imported.

### GX expectation (all datasources)

Pick a *Column values* or *Table shape* type (e.g. *Column values not null*), set the column,
and optionally band severity with **Warn ≥ / Fail ≥ / Critical ≥** over the unexpected-%. Blank
thresholds mean pass/fail.

- **Tolerance (`mostly`)** is a fraction: `0.95` passes if 95% of rows conform. It moves the line
  at which the check passes; it does not change the unexpected-% the bands read, so a warn band
  below your tolerance can still warn on a passing run.
- **Uniqueness on the generic SQL engines** (PostgreSQL, MySQL/MariaDB, Trino, SQL Server,
  Athena, Redshift and BigQuery): DataQ counts *Column values unique* itself, in one `GROUP BY`
  over the table, so its time grows with the table and not with the number of duplicates. Every
  row that holds a duplicated value is unexpected; a null never is, and the unexpected-% is over
  the non-null rows.
- **Negative rules:** *Column values not in set*, *do not match regex*, *match none of a list of
  regexes*, and *Column values null* (for a column that must stay empty).
- **Across columns:** *Compound columns unique* (a multi-column key), *Column A greater than
  column B*, *Column A equals column B*, *Columns sum to a total*, and *Values unique within each
  row* (the listed columns differ within a row).
- **Set comparisons:** *Column distinct values in set* / *contain set* compare the set of values
  the column holds and report which are unexpected or missing. They have no unexpected-%, so
  thresholds on them are ignored.
- **Text shape:** *Column value lengths equal* for fixed-width codes; *match a list of regexes*
  accepts any one (or all) of several formats.
- **Date formats and JSON:** *Column values match a date format* (a Python `strftime` format) and
  *Column values are valid JSON* run only on DataFrame batches: flat files, Iceberg and Unity
  Catalog. They are hidden on Snowflake and the generic SQL engines; use custom SQL there.

### Which expectation types are available

The generated [Check types reference](../reference/check-types.md) lists every type with its
parameters and datasources. DataQ offers a vetted subset of Great Expectations' built-ins, each
executed on both a DataFrame and a SQL batch in CI. The editor, API, MCP and suite import all
validate against the same list, and a refusal says whether a type is unknown or not enabled.

Two groups are left out on purpose. GX's scalar aggregates (`expect_column_mean_to_be_between`
and siblings) have no unexpected-% to band; use the [aggregate monitor](#aggregate-monitor).
Whole-table column-set comparisons are what the [schema-drift monitor](#schema-drift-monitor)
does. For anything else, write custom SQL.

### Type names for `expect_column_values_to_be_of_type`

This also applies to *Column values are of one of several types*
(`expect_column_values_to_be_in_type_list`). GX compares `type_` against a vocabulary that
depends on the engine that runs the check, not the type your catalog shows:

| Datasource | Engine | `type_` to use |
|---|---|---|
| Snowflake | SQL (full dialect type) | `DECIMAL(38, 0)` for `NUMBER`, `VARCHAR(16777216)` for `VARCHAR` |
| PostgreSQL | SQL (full dialect type) | `NUMERIC(12, 2)`, `TIMESTAMP WITH TIME ZONE`, `TEXT`, `INTEGER` |
| MySQL / MariaDB | SQL (type class) | `DECIMAL`, `VARCHAR`, `INTEGER`, `TIMESTAMP`, `DATETIME`, `TINYINT` for `BOOLEAN` |
| Trino | SQL (full dialect type) | `DECIMAL(12, 2)`, `VARCHAR`, `TIMESTAMP(6)`, `TIMESTAMP(6) WITH TIME ZONE`, `BIGINT` |
| Amazon Athena | SQL (bare name) | `DECIMAL`, `TIMESTAMP`, `VARCHAR`, `BIGINT`, `BOOLEAN` |
| Amazon Redshift | SQL (bare name) | `DECIMAL` (not `NUMERIC`), `VARCHAR`, `BIGINT`, `TIMESTAMP`, `TIMESTAMPTZ`, `DATE`, `BOOLEAN`, `SUPER`, `GEOMETRY`; `VARBYTE` reads as `VARCHAR` |
| Google BigQuery | SQL (BigQuery name) | `INTEGER` or `INT64`, `NUMERIC` (not `DECIMAL`), `STRING` (not `VARCHAR`), `TIMESTAMP`, `DATETIME`, `DATE`, `BOOLEAN` or `BOOL` |
| SQL Server | SQL (bare name) | `DECIMAL`, `INTEGER` for `int`, `NVARCHAR`, `DATETIME2`, `DATETIMEOFFSET`, `BIT` |
| Unity Catalog | pandas | `int64` for `BIGINT` (**`float64` if it holds NULLs**), `object` or `str` for `STRING`, `date` for `DATE` |
| ADLS Gen2 / S3 / GCS (CSV) | pandas | `int64` / `float64` / `bool` (NULLs turn integers into `float64`), `object` or `str` for strings |
| ADLS Gen2 / S3 / GCS (Parquet), Iceberg | pandas, Arrow-backed | Arrow-flavoured names; `date` for `DATE` columns; confirm with a dry-run |
| ADLS Gen2 / S3 / GCS (JSON) | pandas, Arrow-backed | Python type names: `int`, `float`, `str`, `bool`; `int64` and `object` do not pass |

**Calibrate with a dry-run.** On the SQL engines and the Arrow-backed sources, a failing result's
observed value carries the exact string GX expected; copy it in. On Unity Catalog and CSV, a
wrong guess fails with no observed value (the preview shows "—"): the column is `object`, so
enter `object` or `str`. The editor's help text under the field gives the advice for the suite's
connection type.

`DATE` columns on Unity Catalog, Parquet and Iceberg stay dates: write date bounds and value sets
as dates (`2026-01-02`). A bound at midnight is read as that date; one with a time of day errors.

### Custom SQL

On every SQL datasource (Snowflake, Unity Catalog and the generic SQL engines; ADR
[0019](../adr/0019-custom-sql-check-kind.md)). Write a read-only query in the editor: **any rows
returned are failures**. Use `{batch}` for the suite's target, e.g.
`SELECT * FROM {batch} WHERE amount < 0`. One read-only statement is enforced on the server.

The result is pass/fail plus the number of rows returned, with no severity bands. On Unity
Catalog the run target must name a schema; without one the custom-SQL checks error (with that
reason) and the suite's other checks still run.

### Snowflake DMF {#snowflake-dmf-adr-0036}

On a Snowflake connection, the **Snowflake DMF** category runs checks on Snowflake's own Data
Metric Functions instead of GX ([ADR 0036](../adr/0036-connection-anchored-check-engines.md)).
The check's `engine` is `dmf`; its kind is still `expectation`, or `freshness` for the DMF
freshness monitor.

- **System types:** null count, null percent, duplicate count, unique count, blank count
  (`VARCHAR`; empty or space-only strings, not NULLs), future-timestamp percent (`DATE`,
  `TIMESTAMP_LTZ`, `TIMESTAMP_TZ`) and accepted values. Every type except unique count needs a
  fail or critical threshold; unique count takes none, since it gets worse downwards.
- **Accepted values** counts rows whose value is not in your list, through
  `SYSTEM$DATA_METRIC_SCAN`, which needs no DMF attached to the table and only `SELECT`. NULLs
  are not violations. It reads the column in full.
- `SCHEMA_CHANGE_COUNT` is not offered: it works only as a DMF attached to the table, which needs
  ownership DataQ's role lacks. Use the schema-drift monitor.

**Custom DMF** runs a function your team created with `CREATE DATA METRIC FUNCTION`. Give its
fully qualified name and the table's columns in the order its `TABLE(...)` argument declares:

```sql
SELECT DATAQ_DB.QUALITY.NEG_AMOUNT(SELECT AMOUNT FROM RETAIL.ORDERS)
```

- Each name part and column must be a plain identifier; an all-lower-case name is left unquoted
  (Snowflake reads it in upper case), any other is quoted as typed. Functions in the `SNOWFLAKE`
  database are refused; use the system types.
- The return value is the metric, banded by the thresholds (higher is worse; fail or critical is
  required) and shown unmasked, so return a count or a percentage, not a data value. The DQ
  dimension starts blank.
- The role needs `USAGE` on the function, its database and schema, and `SELECT` on the table.
- Testing the connection lists the custom DMFs the role can use for the editor to suggest;
  re-test after creating one. You can always type a name.

DMF checks, custom ones included, can be dry-run.

### Databricks DQX {#databricks-dqx-adr-0036}

On a Unity Catalog connection, the **Databricks DQX** category runs row rules with
[Databricks Labs DQX](https://github.com/databrickslabs/dqx) inside your own workspace: not
null, not empty, not null or empty, in list, in range, matches regex, not less than, and not
greater than. Each check reports the number of failing rows and fails on any; optional
thresholds band that count.

**Where it runs.** DataQ does not contain or install DQX; its licence permits use only with
Databricks services. When a run includes DQX checks, DataQ uploads a small notebook to
`/Users/<you>/.dataq/` in the connection user's workspace and submits **one serverless job for
all of the run's DQX checks**. The notebook installs a pinned DQX version and returns failing-row
counts only. Expect about a minute of start-up per run. DQX checks have **no dry-run**.

**Permissions:** the token needs to create workspace files in its home folder and submit
serverless jobs, plus `SELECT` on the table. A rule the workspace rejects errors only that check;
a failed job errors every DQX check in the run. GX checks are unaffected.

**Values are always literals.** DQX evaluates a bare string as Spark SQL, so DataQ builds every
rule itself: columns must be plain identifiers, list values are quoted literals, and limits are
numbers or ISO dates.

**Stream mode.** Each DQX check has a **Read** setting. **Snapshot** (default) evaluates the whole
table. **Stream** evaluates only rows appended since the check's last saved result, for Lakeflow
streaming tables and append-only Delta tables. The job reads the table as a Delta stream
(`availableNow`) and stops once caught up.

- DataQ records the Delta version reached with each result and resumes from it; a run whose
  result was never saved is re-read. The first run reads the whole table.
- Counts cover only the new rows, and the result records the version range. A run with no new
  rows is `skip`.
- **Setup:** set the connection's **DQX checkpoint volume** (`catalog.schema.volume`) and grant
  the token `READ VOLUME` and `WRITE VOLUME`. Without it, stream checks error on their own.
- Only appends are evaluated. A commit that rewrites rows (`UPDATE`, `DELETE`, `MERGE`,
  overwrite) is skipped and counted in `change_commits_skipped`; use snapshot mode on such a
  table. If the table was replaced or its history no longer reaches the recorded version, the
  stream restarts from the whole table (`restarted`).
- Run a stream check more often than the table's `VACUUM` retention (7 days by default). To
  restart from the whole table, run it once in snapshot mode.

### Freshness monitor

*How stale is the target?* Point it at a load or update **timestamp column**: the check measures
hours since `MAX(column)` and bands that age. A **fail or critical threshold is required**.

On a flat file the column is optional. Left blank, the check measures **when the file last
landed** instead. The two catch different failures, and a landing zone usually wants both:

| Blank column (arrival time) | Named column (newest value in the file) |
|---|---|
| Catches "the producer stopped sending files". Costs a listing, no data read. | Catches "files arrive but their data is stale". Reads the resolved file. |

In a CSV, timestamps are text and are parsed: use ISO-8601, since `06/07/2026` is ambiguous. A
numeric column is refused rather than read as an epoch offset. On Snowflake the monitor can also
run as a [DMF](#snowflake-dmf-adr-0036).

### Volume monitor

*Did the load deliver?* Set the expected **minimum and maximum row count**. Thresholds optionally
band the percentage by which the count falls outside the range (a spike can exceed 100%);
without them the check is pass/fail. On a flat file the count is over the one resolved file.

### Aggregate monitor

*Is this column's statistic where it should be?* Pick **mean, median, sum, standard deviation,
min or max** over one numeric column and set **two-sided bands**: *Fail below / Fail above*,
optionally a tighter *Warn* pair inside and a wider *Critical* pair outside. The bands must nest
and are checked when you save. The usual warn/fail/critical thresholds do not apply and are
hidden.

The statistic is stored as the result's metric, so the trend view plots it with the bands.
NULLs are skipped, standard deviation is the sample one (n − 1), and mean, median and standard
deviation are computed in double precision. An empty table, an all-NULL column or a non-numeric
column reports `error`, never a made-up pass. Warehouses compute it in one query; flat files and
Iceberg read the one column under the scan cap.

**Median** is exact wherever it is offered, and not offered on MySQL/MariaDB, Trino, Athena or
BigQuery. The DQ dimension starts blank. A **min or max** over a sensitive column has its value
withheld on every read (run page, trend, comparison, incidents, alerts, API, MCP) with a
`metric_value_redaction` naming the rule; the status still shows. Mean, median, sum and standard
deviation are never withheld.

### Schema-drift monitor

*Did the shape change?* The first run captures a **baseline** of column names and types; each
later run diffs against it and flags an added, dropped or retyped column. It reads metadata, not
data: `information_schema` on most SQL engines (`svv_columns` on Redshift, the metadata API on
BigQuery), the Parquet footer, a CSV header sample or a JSON file's first 1 MiB for flat files,
and table metadata for Iceberg. The baseline never moves on its own; **Re-baseline** once a
change is reviewed.

### PII-drift monitor

*Did a column that looks like personal data appear, unclassified?* In the *Privacy* category.
Each run profiles every column of the target and flags columns whose values look like **email
addresses** or **encoded blobs** and that nobody has classified: no warehouse tag, nothing
inherited through lineage, not in the suite's PII columns, not dismissed
([ADR 0049](../adr/0049-profiler-pii-classification-source.md)).

The first run records the current set as the baseline and reports `skip`. Later runs report the
columns new against that baseline as the metric. The baseline does not move on its own, so the
check keeps failing until the column is classified, dismissed or ignored, or the check is
re-baselined. On a SQL datasource the evidence is each column's top values; on flat files and
Iceberg, the sampled rows. Only the two shapes are detected, so a column it does not flag is
not thereby clean.

### Anomaly monitor

*Is this value abnormal for this table?* Where a volume monitor checks a range you chose, the
anomaly monitor learns the range: it keeps a rolling mean and standard deviation of a metric and
bands each run's **z-score** with the thresholds (fail or critical is required). Available on
the SQL datasources only, since it takes its own measurement over a live SQL connection.

Target metrics:

- `row_count` and `freshness_age_hours` for the whole table;
- `column_profile`: every column's null percentage and distinct count;
- `period_row_count` and `period_sum`: a value per day or week.

**Weekday seasonality** compares each run with the same weekday, so a quiet Sunday is not an
anomaly. Below `min_points` of history the check reports **skip**, never a made-up pass. If the
history learned something it should not have (a bad load, a backfill), an editor can
**Re-baseline** the check from the suite page; attached seasonal periods are kept. The **trend
view** overlays the learned band on the metric history.

**Spread floor.** On a table that barely moves, the standard deviation is tiny, and a change of a
few rows would score a huge z-score. So the spread a run is scored against is never taken as
less than a floor:

| Metric | Default floor | Set it with |
|---|---|---|
| `row_count`, `period_row_count`, `period_sum` | 0.2% of the mean | `spread_floor_pct` (0–100) |
| `freshness_age_hours` | 0.25 hours (15 minutes) | `spread_floor_hours` (0–720) |

The floor matters only where the table's own swing is smaller. With the defaults:

- a steady 68,000-row table needs a change of about 400 rows (0.6%) to reach a z-score of 3,
  where 38 rows used to fail it;
- a 200-row table whose count never moves reaches a z-score of 2.5 when one row is added, a
  warning at most, where it used to fail at once;
- a steady 100-million-row table still reaches a z-score of 4 at a loss of 0.8%;
- a table loaded every 15 minutes reaches a z-score of 4 when its age is an hour above normal.

A higher floor quietens a noisy-in-small-ways table but delays a real incident by as much; set
the key to `0` to score the series' own spread alone. The result reports the spread the run was scored against (`stddev`), the
series' own (`raw_stddev`) and the floor (`spread_floor`). `column_profile` keeps its own floors
(below) and refuses both keys.

#### Column profile

One query per run measures each column's null percentage and distinct count, each with its own
history. The result names the columns that moved, largest deviation first; its metric is the
largest z-score.

- A null rate is flagged in either direction; a distinct count only when it **falls**.
- The spread is never taken as less than 1 percentage point (null rate) or 10% of the mean
  (distinct count), so one stray null in a never-null column is not flagged.
- The first 100 columns in table order are measured. A column the engine cannot cast to a string
  (Redshift `GEOMETRY`, `BOOLEAN`, `SUPER` objects) keeps its null rate and is listed under
  `distinct_unavailable`.

Example: with `{"target_metric": "column_profile", "window": 8, "min_points": 3}` on `orders`,
three runs build the history; when a load leaves `customer_email` empty, the next run reports
`customer_email` · `null_pct` · `100` against a mean of about `2`, and fails.

#### Per-period metrics

`period_row_count` counts the rows whose date falls in each day or week; `period_sum` sums a
numeric column over them. Use them for a table that only grows, where the whole-table count has
no normal to return to.

- `date_column` dates each row, `period` is `day` or `week` (Monday to Sunday), and `period_sum`
  also takes `value_column`.
- Only **complete** periods are judged. `timezone` (an IANA name, default `UTC`) is the zone the
  date values are written in and decides when a day ends; set it to the data's zone. A period is
  judged once it has been closed for `settle_hours` (default 6).
- Each period gets **one** stored point, written the first time it is judged. Later runs report
  it again but do not revise it; the result's `recorded` says whether this run stored a point. A
  period with no rows counts as 0.
- A timestamp with a time zone is read in the warehouse session's zone, which DataQ does not set.
- Changing `date_column`, `period` or `value_column` restarts the history; changing `timezone` or
  `settle_hours` does not.
- **Seeding:** the first run reads up to three years of past periods from the table in one query,
  so the check scores at once. Seeding starts at the period after the first one with rows (that
  one is usually partial). Seeded points are marked `backfilled`, measured ones `observed`, and
  each result's `history` says how many of each it used and how seeding went (`done`, `off`,
  `failed`). Set `backfill: false` on a warehouse that bills per query; a failed seed is retried
  on the next two runs.
- A per-period check keeps three years of periods beyond its window.

#### Yearly seasonality

`yearly: true` (on the per-period metrics and on whole-table `row_count` and
`freshness_age_hours`) also compares with the same time in earlier years, for data with a yearly
rhythm such as a November sale.

- The check works out how this time last year ran against the days around it, and expects the
  same ratio now. If last year's sale day ran at 2.4 times its surroundings, 2.4 times the
  current level is expected; arriving flat fails.
- A peak gets room in proportion to its size; with two or three earlier years, their
  disagreement widens it. The days after a peak are not judged against the peak.
- A day matches the same weekday nearest the same date a year back; a week, the week containing
  that date. Two earlier years are averaged; with three, the median is used.
- Until a period has an earlier year, the check scores as without the setting and
  `yearly.applied` is `false` with a `reason`. When applied, `yearly` gives the `level`,
  `index`, `expected` value, the `matched` periods, their `ratios` and the number of `years`.
- A peak tied to a fixed date (25 December) or one that moves by more than a few days is not
  lined up by this matching; use a declared seasonal period. Not available for the column
  profile.

Example: a daily `period_sum` on `orders.amount`, created on a table that holds last year's data.
On the sale day it expects about 2.4 times the last fortnight's level because last year's sale
day ran at 2.4 times its own; sales of 240 against a level of 100 pass, 100 fails.

**On a whole-table row count or freshness age**, which runs several times a day, the check keeps
its run-by-run history and scores against it, plus a **daily history** used only for the yearly
index: one value per calendar day (the median of that day's runs), in the check's `timezone`,
kept for three years. Recent runs are scaled by their own day's index before the mean is taken,
so the third day of a sale does not become a new normal. The daily history cannot be seeded, so
the first yearly verdict comes a year after `yearly` is switched on; until then `yearly.reason`
is `no_earlier_year` and `daily` says how many days are held and which `day` the run counted
as. Switching `yearly` off keeps both histories.

#### Declared seasonal periods

A workspace calendar of known peaks, for those the weekday matching cannot line up: a sale that
moves, or a fixed date. Workspace admins manage it in **Admin → Calendar** (or under
`/api/v1/admin/seasonal-periods`); anyone signed in can read it, every change is audited, and AI
assistants read it with `list_seasonal_periods`. An entry is **recurring** (a month-and-day range
every year, which may wrap the year end; 29 February is taken as 28 February in other years) or
**dated** (explicit start and end). Dated entries that share a **series** (case-insensitive) are
one period across years.

An entry changes nothing until it is attached: an anomaly check with yearly seasonality on has a
**Declared seasonal periods** picker (the API field is `seasonal_periods`, a list of ids). An
unknown id is refused at save, and an entry a check still names cannot be deleted. While
attached:

- A day inside the period is compared with the same offset into its **previous occurrence**,
  instead of the nearest weekday (`declared.inside` names the entry and the days matched). A
  weekly check matches only weeks that lie wholly inside both occurrences.
- Days inside any attached period are left out of the level (`declared.excluded_from_level`).
- **First year:** with no earlier occurrence, a value above the level is reported as within the
  declared period and not banded (`skipped`, `reason: within_declared_period`); a value below it
  is judged normally, so a failed load during a first-year sale still alerts.
- Every result carries `declared.z_score_without`, `declared.verdict_without` and
  `declared.verdict_changed`, so you can see whether the calendar changed the verdict.

A suite export carries the ids; importing into a workspace whose calendar lacks them is refused.

#### Detected seasonal periods

A check's own history can show its peaks:
`GET /api/v1/suites/{suite_id}/checks/{check_id}/seasonal-periods/detected` (view access), or the
`get_detected_seasonal_periods` MCP tool. A period is detected where the value ran at **1.5
times** its level or more for at least **two days in a row** (or one week on a weekly check).
Seen at about the same time in two or more years it is **recurring**, otherwise **seen once**.
The response lists occurrences by year with peak ratio and how many points were seeded, any
attached entry that overlaps, and how much history stood behind it.

A per-period check is read from its stored periods. A whole-table `row_count` or
`freshness_age_hours` check with yearly seasonality on (for an automatic baseline, the setting it
inherits) is read from its daily history, the same one-value-a-day series its yearly index uses,
with the same thresholds and level. Its dates are days in the check's `timezone`, today is left
out until it ends, and no point is ever seeded, so `backfilled` is always 0. A snapshot table's
sale period can be found this way once the daily history holds it.

Detection changes no verdict. An empty list with a `reason` means nothing could be examined:
`not_a_per_period_metric` (any other check, or the column profile), `yearly_off` (a whole-table
check without yearly seasonality: its daily history is neither read nor added to while the
setting is off, though days from an earlier spell with it on are kept and read again as soon as it
is switched back on), `no_history` (no stored point could be read, for example because the check
has not run, its baseline was dropped, or no day has closed yet), `insufficient_history` or
`invalid_config`. With no reason, nothing reached 1.5 times for long
enough. A peak longer than about half the window lifts the level with it and is reported shorter
than it ran; attaching an entry over it fixes that.

A workspace admin turns a detected period into an entry with
`POST /api/v1/admin/seasonal-periods/promote` with the check, the period's `start` and a `name`,
or with **Promote to calendar** under the trend of a per-period check or a whole-table check with
yearly seasonality on. The history is read again, so a period it no longer shows is refused, as
is one an existing entry already covers. With `attach: true` the check names the new entry in the
same change; an automatic baseline that takes yearly seasonality from the coverage settings keeps
inheriting them. The period is named by the first day of its most recent occurrence (on a
whole-table check, a day in its `timezone`).

**On the trend**, a per-period check's baseline chart shows every stored period (filled points
measured by a run, hollow ones seeded), the band each judged period was scored against, the
yearly expected value as a dashed line, attached entries highlighted and detected periods
outlined. The **Table** view gives the same numbers. In run detail, each result says which period
it judged, its expected value, the entry it fell inside, and whether the calendar changed the
verdict.

A whole-table row count or freshness age with yearly seasonality plots its **runs**, because that
is what each run is scored against: each run's value, the expected value for its day where the
yearly comparison applied, the band it was scored against, attached entries highlighted and
detected periods outlined. The caption says how many runs had the yearly comparison, why the rest
did not (most often no earlier year yet, since the daily history cannot be seeded), and how many
days the daily history holds. The **Table** view lists each run's day, value, band and expected
value. In run detail, **How this run was judged** gives the day it counted as (in the check's
`timezone`), the yearly comparison or why it did not apply, the daily history behind it, and the
calendar's effect.

### Comparison check

*Does this dataset reconcile with that one?* A comparison check diffs the suite's target against
a **source** on any other connection, cross-type and cross-environment (Snowflake DEV against QA,
or a warehouse table against the file it was loaded from;
[ADR 0015](../adr/0015-two-connection-comparison-check-model.md)).

- Rows are joined on the **key columns** you pick; matched rows compare their remaining shared
  columns, with an optional absolute or relative **numeric tolerance**.
- The result buckets rows as matched, mismatched, or present on one side only, with a
  mismatch-% metric that bands through the usual thresholds.
- The result also says how the two schemas differ: the columns that exist only in the source or
  only in the target, and the shared columns that `columns` left out of the comparison. Run
  detail lists them under **Columns** in the check's Reconciliation panel.
- Either SQL side can be a read-only query instead of a table.
- Reads stop at a **row cap** per side (`COMPARISON_MAX_ROWS` by default) and fail rather than
  compare a partial set. Duplicate keys on either side are refused.
- Samples are redacted like every failing-row sample, and a CSV or XLSX report of the
  differences is built on demand, never stored.

### DQ dimension {#dq-dimension-adr-0038}

Every check carries a **DQ dimension**, the quality aspect it measures, separate from its kind
and type ([ADR 0038](../adr/0038-dq-dimension-classification.md)):

| Dimension | Question it answers |
|---|---|
| Accuracy | Does the data match reality or a trusted source? |
| Completeness | Is all the expected data present? |
| Consistency | Do related datasets agree? |
| Integrity | Do relationships between datasets hold? |
| Timeliness | Is the data recent enough? |
| Uniqueness | Are there unexpected duplicates? |
| Validity | Does the data conform to its rules and formats? |

The editor fills it in from the check type (not null → Completeness, freshness → Timeliness),
and you can change it at any time. **Accuracy** and **Integrity** are never guessed, and custom
SQL, custom DMFs and aggregate monitors start blank. A blank dimension is recorded as
*unclassified* and shows as a coverage gap, never silently filed under another dimension.

## Coverage

### Seeing coverage: the asset scorecard

The **asset page** shows *Data quality by dimension*: a score and check count per dimension,
and the dimensions with **no checks at all**.

| What you see | What it means |
|---|---|
| A score bar | Checks exist and evaluated in the latest run. |
| **No signal** | Checks exist but none evaluated (not yet run, or all skipped or errored). Not 0%. |
| Listed under **Not covered** | No checks for that dimension. Not 0%, and not 100%. |

Coverage counts checks, not runs: a new check counts at once. The `3/5 passing` figure counts
checks that passed in the latest run out of all checks; hover it to see what was excluded.
Checks with no dimension are counted separately.

The **asset health score** above the rows is one 0–100 number over every check that evaluated in
each suite's latest **completed** run, with the workspace's severity weights. It includes checks
with no dimension. An asset where nothing evaluated shows **No signal**. Beside it, **vs 7 days
ago** compares with the same calculation a week earlier. The score is the same for everyone who
can see the asset, whether or not they can open its suites.

The **Dashboard** shows the same dimensions across the whole workspace, and **Assets → All
assets** has a **Score** column with **Sort by → Health score, lowest first** (unscored assets
last). The Dashboard's Data Integrity Score is different: it covers every run in a time window
across your suites.

### Automatic coverage: watch every table without writing checks

Switch on **Automatic coverage** on a Snowflake, Unity Catalog or generic SQL connection
(PostgreSQL, MySQL/MariaDB, Trino, SQL Server, Athena, Redshift, BigQuery) and every table its
inventory lists is watched without hand-written checks
([ADR 0047](../adr/0047-automated-coverage-loop.md)). Only an Admin can switch it on.

For each table DataQ creates a suite marked **Automatic**, named `Auto: <table>`, with a daily
schedule and checks that compare the table with its own history:

| Check | What it reports |
|---|---|
| Row count is normal | Row count against the same weekday in earlier weeks. |
| Data is fresh | Age of the newest value in a load or event timestamp column. |
| Schema is unchanged | Any added, removed or retyped column. |
| Column profile is normal | Each column's null rate and distinct count against their history. |

The row-count, freshness and column-profile checks are anomaly checks. By default they warn at 3
standard deviations, fail at 4 and go critical at 6, over a window of 8 same-weekday runs, and
skip until there are 4, so a new suite starts scoring in its fifth week. The freshness check is
added after the first run, once the schema check has recorded the columns; it prefers a column
like `loaded_at` or `updated_at` and says so if the table has none. A schema change fails.

For example, with coverage on for a connection whose inventory lists `shop.public.orders`, the
next daily pass creates *Auto: shop.public.orders* with the row-count, schema and column-profile
checks; after its first run it adds *Data is fresh* on `ordered_at`.

#### Coverage settings

A workspace admin can change those defaults without editing checks. There are two groups:

- **Sensitivity:** the warn, fail and critical deviations, separately for row count, freshness and
  column profile.
- **Baseline shape:** the window, the minimum history, weekday seasonality, and **yearly
  seasonality** (off by default; row count and freshness only).

Each group comes from the nearest level that sets it: the table's override (on its asset page,
*Sensitivity of this table's automatic checks*), then the workspace setting (**Admin → Settings →
Automatic coverage**), then the built-in default. A level sets a group whole or not at all; a
table override that sets the shape without yearly has yearly off. In the API these are
`PUT /admin/coverage`, `auto_coverage_config` on `PATCH /assets/{id}`, and
`GET /assets/{id}/coverage-settings`, which shows what a table resolves to and where each group
came from.

Automatic checks **inherit** the settings on each run, so a change reaches every table on its
next run. Each result records the values it was scored against. Such checks carry an **Inherited
thresholds** tag. Editing a threshold or the shape of one check fixes all its values at what was
in effect, with your change; renaming or disabling it does not. To hand it back, use **Follow the
coverage settings** in the editor, or save it with `inherit_coverage_settings: true`. An exported
suite records the flag and the current values; importing it as a new suite gives ordinary checks
with those numbers.

Shortening the window trims older history on the next run (the form warns first). Switching
yearly on makes each table's row-count and freshness checks keep one value a day for three
years, which is why it is off by default, and it needs a year of that history before it changes
a verdict.

#### Suggested rules, incidents and cost

- **Suggested rules wait for you.** Once a week DataQ profiles each covered table and proposes
  *never null* (no nulls in at least 100 rows), *unique* (an id-like column with all values
  distinct) and *one of these values* (2 to 10 distinct values). They appear under **Suggested
  rules** on the suite page with the reason. Accept to add the check; a rejected rule is never
  proposed again. **Suggest checks** (the AI feature) saves its validated suggestions to the same
  list, marked **AI-suggested**; DataQ never calls the model on its own. A sensitive column is
  never proposed as a value set, and a value-set suggestion on a column marked sensitive later is
  shown as **Values withheld** and can only be rejected.
- **Your changes win.** Edit, snooze or share these suites like any other. DataQ only adds missing
  checks; it never changes one you edited, and never re-adds one you deleted.
- **Leave a table out** with *Include in automatic coverage* on its asset page. Its suite is
  paused, not deleted. Switching coverage off for the connection pauses all its automatic suites.
- **Cost.** Each table runs once a day, at a time spread across the day. Row count and freshness
  are cheap aggregates, but the **column-profile check reads the whole table** (up to 100
  columns). On Athena and BigQuery that is a full scan of every covered table every day: estimate
  it first, and exclude large tables or delete their column-profile check. A connection covers at
  most 500 tables (`AUTO_COVERAGE_MAX_ASSETS`); the first 500 by name are covered and the rest
  logged.
- **Say what an incident was.** Resolving any incident asks *What was it?*: **Fixed**, **Expected
  change** or **False positive**. Unanswered is recorded as not stated.
- **Is it working?** The Dashboard's **Coverage** panel shows *Assets watched* (the share of
  inventory assets with a suite that completed a run evaluating at least one check in the last 7
  days, split into authored and automatic-only) and *False positives* (of automatic-suite
  incidents resolved in the last 30 days with a stated answer, the share marked false positive),
  split by check and by connection. With no stated answers it says "Not measured". If the column
  profile causes most false positives, loosen that check's sensitivity and leave the others.
- **Who can see them.** Automatic suites have no human owner. Admins see and can share them;
  everyone sees the asset health that includes them.

## Run it

Run a suite now, on a [cron schedule](scheduling.md), or when a pipeline triggers it
([Orchestration](orchestration.md)). Results appear on the **Results** page, the asset and the
**Dashboard**; failures alert per the suite's [notification settings](notifications.md).
Severity comes from the thresholds (warn < fail < critical;
[ADR 0016](../adr/0016-severity-derivation-semantics.md)); see
[Best practices](best-practices.md#5-make-severity-tiers-mean-something) for choosing them.
