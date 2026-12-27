#!/bin/bash
# Creates readonly_user: the only login the app uses to run LLM-written SQL.
# Runs after 01-chinook.sql has created and filled the chinook database.
set -e

: "${READONLY_PASSWORD:?READONLY_PASSWORD must be set}"

# The password goes in as a psql variable (:'ro_password'), so psql quotes it safely.
# The quoted 'EOSQL' stops the shell from touching anything inside the SQL.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname chinook \
     -v ro_password="$READONLY_PASSWORD" <<'EOSQL'
CREATE ROLE readonly_user LOGIN PASSWORD :'ro_password';

-- Only readonly_user (and the admin) may connect to chinook.
REVOKE ALL ON DATABASE chinook FROM PUBLIC;
GRANT CONNECT ON DATABASE chinook TO readonly_user;

-- It can see the tables and read them, nothing else: no INSERT, UPDATE, DELETE or CREATE.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO readonly_user;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO readonly_user;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO readonly_user;

-- Extra layers in the database itself, even if the app forgets its own:
-- every session starts read-only, and no statement may run longer than 5 seconds.
ALTER ROLE readonly_user SET default_transaction_read_only = on;
ALTER ROLE readonly_user SET statement_timeout = '5s';
EOSQL

echo "readonly_user created"
