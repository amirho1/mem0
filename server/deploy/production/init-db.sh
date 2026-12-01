#!/bin/bash
set -euo pipefail
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv app_password MEM0_PG_APP_PASSWORD
SELECT format('CREATE ROLE mem0 WITH LOGIN PASSWORD %L', :'app_password') \gexec
CREATE DATABASE mem0_app OWNER mem0;
CREATE DATABASE mem0_vectors OWNER mem0;
REVOKE CONNECT ON DATABASE mem0_app FROM PUBLIC;
REVOKE CONNECT ON DATABASE mem0_vectors FROM PUBLIC;
\connect mem0_vectors
CREATE EXTENSION vector;
SQL
