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
listen_addresses = ''
shared_preload_libraries = 'babelfishpg_tds'
allow_system_table_mods = on
password_encryption = 'scram-sha-256'
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
babelfishpg_tds.listen_addresses = '*'
babelfishpg_tds.tds_ssl_encrypt = on
babelfishpg_tsql.database_name = 'babelfish_db'
babelfishpg_tsql.migration_mode = 'multi-db'
CONF
echo "host all all all scram-sha-256" >>"$DATA/pg_hba.conf"

pg_ctl -D "$DATA" -w -o "-c babelfishpg_tds.listen_addresses=127.0.0.1" start >/dev/null
psql -qv ON_ERROR_STOP=1 -v pw="$BABELFISH_PASSWORD" -d postgres <<'SQL'
CREATE USER babelfish_admin WITH CREATEDB CREATEROLE INHERIT PASSWORD :'pw';
CREATE DATABASE babelfish_db OWNER babelfish_admin;
\c babelfish_db
CREATE EXTENSION babelfishpg_tds CASCADE;
GRANT ALL ON SCHEMA sys TO babelfish_admin;
ALTER USER babelfish_admin CREATEDB;
CALL sys.initialize_babelfish('babelfish_admin');
SQL
pg_ctl -D "$DATA" -w stop >/dev/null
exec postgres -D "$DATA"
