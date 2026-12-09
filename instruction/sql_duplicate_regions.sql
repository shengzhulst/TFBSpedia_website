-- List of duplicate regions, so that searches and downloads show each region once.
--
-- "TFBS_position" holds some regions more than once: the same chromosome,
-- start and end under several IDs (118,392 extra copies in human, 845 in
-- mouse; one region is stored 29 times).  The copies are identical in every
-- respect the site shows -- same TFs, same cell lines, same evidence rows.
--
-- The results table used to fetch 25 rows and then hide the repeats, so a page
-- could come up nearly empty: the first page for FOXP3 showed 3 rows, because
-- 24 of its first 25 regions were 12 copies each of two regions.
--
-- This table lists every copy except the one with the lowest ID.  Searches
-- and downloads skip the IDs in it, so pages are full and the total above the
-- table counts each region once.  Nothing is deleted from the database; a
-- direct link to a copy's detail page still works.
--
-- Run once against each database, and again after loading a new one (it
-- rebuilds the list).  Takes about a minute on human; the table is 10 MB.
--
--     psql -U postgres -d tfbspedia_human -f instruction/sql_duplicate_regions.sql
--     psql -U postgres -d tfbspedia_mouse -f instruction/sql_duplicate_regions.sql
--
-- Then empty download_cache/ and restart the site, so that totals and files
-- worked out before are not served again.

\set ON_ERROR_STOP on

SET work_mem = '256MB';

BEGIN;

DROP TABLE IF EXISTS "tfbs_duplicate_region";

CREATE TABLE "tfbs_duplicate_region" AS
SELECT "ID"
FROM (
    SELECT "ID",
           min("ID") OVER (PARTITION BY "seqnames", "start", "end") AS first_id
    FROM "TFBS_position"
) copies
WHERE "ID" <> first_id
ORDER BY "ID";

ALTER TABLE "tfbs_duplicate_region" ADD PRIMARY KEY ("ID");

COMMIT;

VACUUM (ANALYZE) "tfbs_duplicate_region";
