-- The comment of a table is its question, and then what a reader must know.
CREATE VIEW help AS
WITH commented AS (
  SELECT function_name AS name, parameters, comment, 0 AS rank FROM duckdb_functions()
  UNION ALL SELECT view_name, [], comment, 1 FROM duckdb_views()
  UNION ALL SELECT table_name, [], comment, 2 FROM duckdb_tables())
SELECT name, parameters, split_part(comment, chr(10), 1) AS question, array_to_string(split(comment, chr(10))[2:], ' ') AS details
FROM commented WHERE comment IS NOT NULL ORDER BY rank, name;
