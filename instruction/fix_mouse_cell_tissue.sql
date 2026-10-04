-- Rebuild the mouse TFBS_cell_or_tissue table from tf_evidence.
--
--     psql -U postgres -d tfbspedia_mouse -f instruction/fix_mouse_cell_tissue.sql
--
-- WHY
-- ---
-- In the v2 mouse dump, TFBS_cell_or_tissue.cell_tissue disagrees with the cell
-- attribution in tf_evidence.  Human does not have this problem: every one of
-- its (region, cell) pairs matches tf_evidence exactly.
--
-- The mouse labels have been degraded in two different ways:
--
--   * truncated at the first space -- "ALVEOLAR" for "ALVEOLAR MACROPHAGES",
--     "ES" for "EMBRYONIC STEM CELLS".  Not one of the 390 mouse labels
--     contains a space, whereas 459 of the 1,089 human labels do, and 326 of
--     the 390 are exactly the first token of a dictionary label.
--   * spaces replaced by underscores -- "MEGAKARYOCYTE_PROGENITOR_CELL".
--
-- The truncation is lossy and cannot be undone from the column itself: only 249
-- of the 390 labels map to a single dictionary entry, 77 are ambiguous (one
-- matches 33 entries) and 64 match nothing.  Taking the exact, underscore and
-- alias routes together still resolves only 188 of 390.
--
-- tf_evidence does carry the full attribution, via cell_dictionary, so the
-- table is rebuilt from there rather than repaired in place.  Checked before
-- writing this:
--
--   * no region_id in tf_evidence is missing from TFBS_position, so the
--     foreign key still holds;
--   * no region currently in TFBS_cell_or_tissue is dropped -- the rebuild is
--     a strict superset, adding 48,629 regions that had evidence but no row;
--   * the longest dictionary label is 76 characters, inside varchar(100).
--
-- Expect roughly 29.6M rows to become 35.9M, and 390 truncated labels to become
-- the 556 full ones.
--
-- The previous table is kept as TFBS_cell_or_tissue_truncated_backup.  Drop it
-- once the site has been checked; it costs about 1.7 GB.
--
-- This repairs the loaded database.  The dump itself is still wrong, so the
-- same fault returns on the next reload -- the real fix belongs in whatever
-- builds TFBS_cell_or_tissue for mouse, which should take the cell label
-- straight from cell_dictionary instead of a truncated string.

\set ON_ERROR_STOP on

BEGIN;

-- Refuse to run against a database that does not look like the mouse v2 one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                   WHERE table_name = 'tf_evidence') THEN
        RAISE EXCEPTION 'tf_evidence is missing -- is this the v2 database?';
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.tables
               WHERE table_name = 'TFBS_cell_or_tissue_truncated_backup') THEN
        RAISE EXCEPTION 'backup table already exists -- this fix has run before';
    END IF;
END $$;

CREATE TABLE "TFBS_cell_or_tissue_rebuilt" (
    "ID"        integer,
    cell_tissue character varying(100)
);

INSERT INTO "TFBS_cell_or_tissue_rebuilt" ("ID", cell_tissue)
SELECT DISTINCT e."region_id", c."cell_label"
FROM "tf_evidence" e
JOIN "cell_dictionary" c ON c."cell_id" = e."cell_id";

CREATE INDEX tfbs_cell_or_tissue_rebuilt_idx
    ON "TFBS_cell_or_tissue_rebuilt" ("ID");

-- Swap, keeping the old table and its index under new names.
ALTER INDEX tfbs_cell_or_tissue_idx RENAME TO tfbs_cell_or_tissue_backup_idx;
ALTER TABLE "TFBS_cell_or_tissue" RENAME TO "TFBS_cell_or_tissue_truncated_backup";

ALTER TABLE "TFBS_cell_or_tissue_rebuilt" RENAME TO "TFBS_cell_or_tissue";
ALTER INDEX tfbs_cell_or_tissue_rebuilt_idx RENAME TO tfbs_cell_or_tissue_idx;

ALTER TABLE "TFBS_cell_or_tissue"
    ADD CONSTRAINT "TFBS_cell_or_tissue_ID_fkey"
    FOREIGN KEY ("ID") REFERENCES "TFBS_position"("ID");

COMMIT;

ANALYZE "TFBS_cell_or_tissue";

-- What changed.
SELECT 'rebuilt' AS table_state,
       count(*) AS rows,
       count(DISTINCT cell_tissue) AS distinct_labels
FROM "TFBS_cell_or_tissue"
UNION ALL
SELECT 'previous (kept as _truncated_backup)',
       count(*), count(DISTINCT cell_tissue)
FROM "TFBS_cell_or_tissue_truncated_backup";
