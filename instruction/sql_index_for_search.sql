-- Index required by searches for a genomic region or a whole chromosome
-- (the search box and batch search, /api/tfbs/ and /api/v1/regions/).
--
-- "TFBS_position" had only its primary key on "ID", so finding the regions
-- inside chr7:10,000-2,000,000 meant reading all 66 million rows: 2-3 seconds
-- for the count and again for the page, on every page of results.
--
-- With this index the same search reads only the entries between the
-- interval's two edges, already in the order the results are shown in
-- ("start", "end", "ID"), and never touches the table itself -- every column
-- the search needs is in the index.
--
-- Run once against each database.  CONCURRENTLY keeps the table usable while
-- the index builds and must not run inside a transaction block, so use
-- psql -f (not BEGIN/COMMIT):
--
--     psql -U postgres -d tfbspedia_human -f instruction/sql_index_for_search.sql
--     psql -U postgres -d tfbspedia_mouse -f instruction/sql_index_for_search.sql
--
-- If a build is interrupted it leaves an INVALID index behind; drop it
-- (DROP INDEX IF EXISTS tfbs_position_location_idx) and re-run.

SET maintenance_work_mem = '2GB';
SET max_parallel_maintenance_workers = 4;

CREATE INDEX CONCURRENTLY IF NOT EXISTS tfbs_position_location_idx
    ON "TFBS_position" ("seqnames", "start", "end", "ID");

-- Also refreshes the visibility map, which is what lets the scans above skip
-- the table.
VACUUM (ANALYZE) "TFBS_position";
