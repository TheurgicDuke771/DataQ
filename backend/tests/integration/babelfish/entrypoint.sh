#!/bin/sh
# A throwaway cluster: initialised on every start, from the certificate mounted at /tls.
set -eu
: "${BABELFISH_PASSWORD:?set BABELFISH_PASSWORD}"
DATA=/var/lib/babelfish/data
rm -rf "$DATA"
initdb -D "$DATA" -E UTF8 --locale=C.UTF-8 --auth-local=trust --auth-host=scram-sha-256 >/dev/null
cp /tls/server.crt /tls/server.key "$DATA/"
chmod 600 "$DATA/server.key"
cat >>"$DATA/postgresql.conf" <<CONF
listen_addresses = '*'
shared_preload_libraries = 'babelfishpg_tds'
allow_system_table_mods = on
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
babelfishpg_tds.tds_ssl_encrypt = on
babelfishpg_tsql.database_name = 'babelfish_db'
babelfishpg_tsql.migration_mode = 'multi-db'
CONF
# TDS logins cannot use SCRAM; the password crosses inside TDS's own TLS.
echo "hostssl all all all password" >>"$DATA/pg_hba.conf"

pg_ctl -D "$DATA" -w start >/dev/null
psql -qv ON_ERROR_STOP=1 -v pw="$BABELFISH_PASSWORD" -d postgres <<'SQL'
CREATE USER babelfish_admin WITH SUPERUSER PASSWORD :'pw';
CREATE DATABASE babelfish_db OWNER babelfish_admin;
\c babelfish_db
CREATE EXTENSION babelfishpg_tds CASCADE;
GRANT ALL ON SCHEMA sys TO babelfish_admin;
-- Babelfish has no REFERENTIAL_CONSTRAINTS view. SQLAlchemy reads it to reflect foreign keys
-- before several GX metrics, so they would all error. The seed has no foreign keys: empty is true.
CREATE VIEW information_schema_tsql.referential_constraints AS
  SELECT n::sys.nvarchar(128) AS "CONSTRAINT_CATALOG", n::sys.nvarchar(128) AS "CONSTRAINT_SCHEMA",
    n::sys.nvarchar(128) AS "CONSTRAINT_NAME", n::sys.nvarchar(128) AS "UNIQUE_CONSTRAINT_CATALOG",
    n::sys.nvarchar(128) AS "UNIQUE_CONSTRAINT_SCHEMA",
    n::sys.nvarchar(128) AS "UNIQUE_CONSTRAINT_NAME", n::sys.varchar(7) AS "MATCH_OPTION",
    n::sys.varchar(11) AS "UPDATE_RULE", n::sys.varchar(11) AS "DELETE_RULE"
  FROM (SELECT ''::text AS n) AS none WHERE false;
GRANT SELECT ON information_schema_tsql.referential_constraints TO PUBLIC;
CALL sys.initialize_babelfish('babelfish_admin');
SQL
pg_ctl -D "$DATA" -w stop >/dev/null
exec postgres -D "$DATA"
