-- What is known about all flights. database.py fills the table. Tables that commands wrote get a column `flight`.
CREATE TABLE flights (flight INTEGER, state VARCHAR, submitted BIGINT, seconds DOUBLE, project VARCHAR, branch VARCHAR, "commit" VARCHAR,
  dirty BOOLEAN, directory VARCHAR, "by" VARCHAR, command VARCHAR, note VARCHAR, result VARCHAR, exit_code INTEGER, started_ns BIGINT, ended_ns BIGINT);
COMMENT ON TABLE flights IS
'Which flights are there, where did they come from, and how did they end?';
CREATE VIEW help AS
SELECT table_name AS name, []::VARCHAR[] AS parameters, comment AS question, '' AS details FROM duckdb_tables() WHERE comment IS NOT NULL
UNION ALL SELECT view_name, [], comment, '' FROM duckdb_views() WHERE comment IS NOT NULL ORDER BY name;
