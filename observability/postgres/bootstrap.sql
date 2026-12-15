-- Repeatable on an existing volume: never drop databases or reset role passwords.
\getenv langfuse_password LANGFUSE_DB_PASSWORD
\getenv agent_password AGENT_DB_PASSWORD

SELECT 'CREATE DATABASE capstone OWNER postgres'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'capstone') \gexec

SELECT format('CREATE ROLE langfuse LOGIN PASSWORD %L', :'langfuse_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'langfuse') \gexec
SELECT 'CREATE DATABASE langfuse OWNER langfuse'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'langfuse') \gexec

SELECT format('CREATE ROLE agent_state LOGIN PASSWORD %L', :'agent_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_state') \gexec
SELECT 'CREATE DATABASE agent OWNER agent_state'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'agent') \gexec
