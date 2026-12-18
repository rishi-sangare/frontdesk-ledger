-- Runs once, when the Postgres volume is first created. n8n keeps its own workflows and
-- credentials in a separate database from the front desk's data.
CREATE DATABASE n8n;
