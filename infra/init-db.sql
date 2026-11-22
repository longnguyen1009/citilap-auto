-- Initialize separate users and databases per 04-architecture.md §3.3 & IMP-09
-- Reads container environment variables via psql \getenv (PostgreSQL 16+) instead of hardcoded passwords.
\set ON_ERROR_STOP on
\getenv cw_pw CHATWOOT_DB_PASSWORD
\getenv df_pw DIFY_DB_PASSWORD
\getenv br_pw BRIDGE_DB_PASSWORD

-- Fail closed if any required password environment variable is empty
SELECT CASE
    WHEN :'cw_pw' = '' OR :'df_pw' = '' OR :'br_pw' = ''
    THEN 1 / 0
    ELSE 1
END;

CREATE USER cw WITH PASSWORD :'cw_pw';
CREATE DATABASE chatwoot OWNER cw;
\c chatwoot
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS vector;

\c postgres
CREATE USER df WITH PASSWORD :'df_pw';
CREATE DATABASE dify OWNER df;
\c dify
CREATE EXTENSION IF NOT EXISTS vector;

\c postgres
CREATE USER br WITH PASSWORD :'br_pw';
CREATE DATABASE bridge OWNER br;
\c bridge
CREATE SCHEMA IF NOT EXISTS bridge AUTHORIZATION br;
GRANT ALL PRIVILEGES ON DATABASE bridge TO br;
GRANT ALL PRIVILEGES ON SCHEMA bridge TO br;
