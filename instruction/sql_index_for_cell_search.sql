-- Index for searches that involve a cell line or tissue.
--
-- Three searches were still slow after sql_index_for_search.sql, 10-30 seconds
-- the first time each was asked:
--
--   * TF + cell line + "ChIP-seq" or "Predicted" filter (CTCF in K-562)
--   * a whole chromosome + cell line
--   * a cell line on its own (API: /api/v1/regions/?cell_type=K-562)
--
-- All three had the same cause: no index on "tf_evidence" held everything the
-- search needed, so Postgres found the rows through an index and then fetched
-- each one from the 20 GB table to read the missing column -- "evidence" in
-- the first case, "region_id" in the other two.
--
-- This index holds all four columns, so those searches are answered from the
-- index alone.  It also does everything the two indexes that came with the
-- database dump did, so they are dropped afterwards:
--
--   tf_evidence_cell_idx (cell_id, tf_id)             -- a prefix of the new one
--   tf_evidence_tf_idx   (tf_id, cell_id, region_id)  -- the site never looks a
--                                                        TF up here without a
--                                                        cell line (that goes
--                                                        through "TFBS_name")
--
-- Disk space (human / mouse):
--   new index                    +14 GB   / +1.3 GB   needed free while it builds
--   dropping the two old ones    -13.2 GB / -1.3 GB
--   net once the script is done  about +1 GB / +0.1 GB
--
-- Takes about 10 minutes on human and under a minute on mouse.  The site can
-- stay up: building blocks writes to the table, not reads.  Run once against
-- each database:
--
--     psql -U postgres -d tfbspedia_human -f instruction/sql_index_for_cell_search.sql
--     psql -U postgres -d tfbspedia_mouse -f instruction/sql_index_for_cell_search.sql
--
-- Safe to re-run.  If the build is interrupted nothing is left behind and the
-- old indexes are still in place; just run it again.

\set ON_ERROR_STOP on

SET maintenance_work_mem = '2GB';
SET max_parallel_maintenance_workers = 4;

CREATE INDEX IF NOT EXISTS tf_evidence_cell_tf_region_idx
    ON "tf_evidence" ("cell_id", "tf_id", "region_id", "evidence");

-- Only reached if the index above exists (ON_ERROR_STOP).
DROP INDEX IF EXISTS tf_evidence_cell_idx;
DROP INDEX IF EXISTS tf_evidence_tf_idx;

-- Refreshes the planner's statistics and the visibility map, which is what
-- lets the scans skip the table.
VACUUM (ANALYZE) "tf_evidence";
