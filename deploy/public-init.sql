-- New public volume only. The API/migrator never receive the cluster admin password.
\getenv reader_password READER_PASSWORD
CREATE ROLE reader LOGIN PASSWORD :'reader_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
REVOKE ALL ON DATABASE reader FROM PUBLIC;
GRANT CONNECT, CREATE, TEMP ON DATABASE reader TO reader;
