# TFBSpedia website: development notes

Notes for whoever works on this code next (written for Claude Code sessions,
readable by anyone). Keep it current: when a task changes how the site works,
update the relevant section and add a line to the log at the bottom.

## What this is

A Django 4.2 site over two PostgreSQL databases of transcription factor binding
sites, one per species. Live at https://tfbspedia.dcmb.med.umich.edu (gunicorn
behind a proxy). The owner deploys to the server by hand; work is done and
tested locally, then handed over with explicit server steps in
`instruction/server_deployment.md`.

Tasks are numbered ("Task 9") in the owner's own guide file, which lives
outside this repository.

## Where things are

| Path | What |
|---|---|
| `home/views.py` | every page, the search queries, the public API (`/api/v1/`) |
| `home/downloads.py` | CSV download engine: build once into a disk cache, serve with resume |
| `home/tf_summary.py` | the per-TF summary above a TF search; the list of repeat-rich TFs |
| `home/urls.py` | routes |
| `core/settings.py` | databases (`human`, `mouse`; `default` is mouse), cache, `SITE_URL` |
| `gunicorn-cfg.py` | production server settings (threaded workers) |
| `templates/pages/` | page templates; `about.html`, `api_docs.html` are prose |
| `templates/includes/` | `charts.html` (the chart library both pages draw with: colours, sizes, animation, click-to-select); `topbar.html`; `tf_summary.html` (summary panel and logo drawing); `overview.html` (home page source x assay panel); `tour.html` (guided tour, steps listed at its top) |
| `instruction/` | SQL scripts the databases need, the database checker, the load script, the deployment guide |
| `staticfiles/documents/database_stats_*.json` | pre-computed home page and About page figures |
| `staticfiles/documents/tf_summary_*.json` | pre-computed per-TF figures (`instruction/make_tf_summaries.py`) |
| `staticfiles/documents/tf_cells_*.json` | TF -> cell lines with data, and whether measured or predicted (`make_tf_summaries.py`; `--cells-only` rebuilds just these) |
| `staticfiles/documents/tf_motifs.json` | JASPAR and HOCOMOCO count matrices (`instruction/make_tf_motifs.py`) |
| `staticfiles/documents/database_overview.json` | experiment counts for the home page overview; hand-edited, taken from the preprint figure |
| `staticfiles/documents/examples/` | example upload files, served by `download_example` |

## Running locally

The virtualenv's script shebangs are stale, so call modules through its Python:

```bash
TFBS_djange/bin/python -m gunicorn --config gunicorn-cfg.py core.wsgi   # as in production
GUNICORN_BIND=127.0.0.1:5005 TFBS_djange/bin/python -m gunicorn --config gunicorn-cfg.py core.wsgi
TFBS_djange/bin/python instruction/check_database_compatibility.py       # must print PASSED
```

Local databases: `tfbspedia_human`, `tfbspedia_mouse`, user `postgres`,
PostgreSQL 17. There is no test suite; changes are checked by timing real
searches and comparing totals against direct SQL.

## Database facts worth knowing

- `TFBS_position` (66M rows, human): one row per region. `ID` was handed out
  chromosome by chromosome.
- `TFBS_name` (226M): region to TF, columns `TFBS` (ChIP-seq) and
  `predicted_TFBS`. Used for TF searches without a cell line.
- `tf_evidence` (474M, partitioned by `region_id`, one partition per
  chromosome): TF, cell and assay on one row. Used whenever a cell line is
  selected. `evidence` is `b` (ChIP-seq) or `p` (predicted).
- `tfbs_name_counts`: pre-computed regions per TF. Counts every copy of a
  duplicated region.
- `tfbs_duplicate_region`: IDs of extra copies of regions stored more than once
  (118,392 in human). Copies are identical in names, cells and evidence.
- TF names are case-sensitive (`SOX2` works in mouse, `Sox2` returns nothing).

Objects the site needs that the database dump does not contain, each with a
script in `instruction/`:

| Object | Script |
|---|---|
| `tfbs_name_tfbs_id_idx`, `tfbs_name_predicted_id_idx` | `sql_index_for_downloads.sql` |
| `tfbs_position_location_idx` | `sql_index_for_search.sql` |
| `tf_evidence_cell_tf_region_idx` (replaces two dump indexes) | `sql_index_for_cell_search.sql` |
| `tfbs_duplicate_region` | `sql_duplicate_regions.sql` |

`check_database_compatibility.py` verifies all of them; add anything new there.

## Decisions that are easy to undo by accident

- **TF search uses one UNION branch per name per column**, never
  `"TFBS" = x OR "predicted_TFBS" = x`. The OR form cannot use an index and
  scans 226M rows (12-20 s).
- **Names are resolved to IDs in Python** before querying `tf_evidence`
  (`_resolve_tf_ids`, `_resolve_cell_ids`). Left as subqueries, the planner
  picks a plan that takes 10 s instead of 50 ms.
- **`enable_hashagg=off` is set on every connection** (`DATABASE_OPTIONS`).
  With the default 4 MB `work_mem`, de-duplicating a cell line's regions by
  hashing stalls for minutes for some cell lines (Hep-G2) and not others.
  Sorting takes 1-3 s for all of them.
- **The min/max ID lookup for a chromosome has an `OFFSET 0`** to stop the
  planner walking the primary key (6 s instead of 0.2 s).
- **Duplicate regions are removed inside the query** (`_not_duplicate`), not
  after fetching a page. Removing them afterwards left pages nearly empty
  (FOXP3 showed 3 rows of 25). For `tf_evidence` the filter goes after
  `DISTINCT`, which is about half the work.
- **Totals are cached** in memory and in Django's file cache under
  `download_cache/queries`. The cache key includes the SQL text, so changing a
  query invalidates it; changing the data does not. Empty `download_cache/`
  after a database reload.
- **Downloads are built by a background thread into `download_cache/`** and
  every request tails or serves that file. That is what makes simultaneous
  downloads share one build and makes Range/resume work. Do not go back to
  streaming rows straight from a cursor.
- **gunicorn must run threaded workers.** One sync worker serves one request
  at a time and kills requests after 30 s; that was the "502 Proxy Error" and
  the failed downloads.
- **Per-TF summaries are files, not queries.** Counting one TF live takes up
  to 18 s (CTCF), so `make_tf_summaries.py` counts all of them once. The file
  leaves duplicate regions out, so "Binding regions" equals the search total.
  The owner asked for this to be solved in code, without new database objects.
- **The cell line menu is filtered from a file** (`tf_cells_*.json`, read by
  `tf_summary.cells_for`), not a query: the query takes 1.5-5 s, too slow to
  run as someone types. `get_all_cell_tissues` falls back to the query if the
  file is missing. It returns the full list when the box holds a region or a
  name that is not (yet) a TF. Sites whose source named no cell line sit
  under the UNKNOWN cell; the menu offers it last, as "Unknown", when the TF
  has such sites (the owner asked for this). For some TFs it is the only
  choice for ChIP-seq (FOXP3).
- **Confident score runs 2-8 (human) and 2-4 (mouse)**, never 0: every site
  has at least one source and one technique. The detail page's marker is
  placed on that range.
- **Logos are drawn in the page from count matrices**, so no page view depends
  on jaspar.elixir.no or hocomoco13.autosome.org being reachable.
- **Locations are checked against the `chromosome` enum** before querying
  (`_known_chromosomes`); an unknown name is an SQL error otherwise. chrX, chrY
  and chrM are accepted, in any letter case.
- **API links use `settings.SITE_URL`**, not the request's host, because the
  proxy hides the public address.

## Known gaps

- The TF list download and the home page figures still count every copy of a
  duplicated region, so they can be slightly higher than a search total
  (FOXP3: 18,490 against 16,285).
- A cell line on its own through the API takes 3-4 s the first time.
- First build of a very large download takes 20-60 s.
- Batch search pages each uploaded term separately.
- `templates/pages/index.html` still carries the notice "Number of entries may
  not match the number of downloads due to TFBS overlap", which is no longer
  true for searches.

## Log

| Date | Task | Change |
|---|---|---|
| 2026-12-09 | 9 | Search queries rewritten to use indexes; region index added; totals cached. Download engine with disk cache, shared builds and resume. Threaded gunicorn config. API uses `SITE_URL`. Download notification removed. |
| 2026-12-09 | 9 (update) | One `tf_evidence` index replacing two, for cell-line searches. `enable_hashagg=off`. Chromosome ID-range fix. |
| 2026-12-09 | 10 | Duplicate regions hidden through `tfbs_duplicate_region`; totals, pages and downloads now agree. |
| 2026-12-09 | 11 | About page rewritten (shorter text, source and assay tables, bioRxiv citation, contacts). `instruction/server_deployment.md` and this file added. Load script runs all SQL scripts and empties the cache. |
| 2026-12-09 | 12 | TF summary above TF searches (motif logos, tiles, charts) and a note for 17 repeat-rich TFs (human). BED upload and example files. chrX/chrY searches. Home page overview panel replacing the source and assay charts. Quick tour. |
| 2026-12-09 | 13 | Charts redesigned on one shared library (`includes/charts.html`): larger type, one colour per chart by subject (cell lines blue, TFs orange, chromosomes aqua, context violet, scores violet/yellow), grow-in animation, click a bar to select it and read its exact value. Subtitles, "Show table" links, tile notes and the "Counted" dates removed. TF summary laid out in two rows of two. |
| 2026-12-19 | 14 | Confident score range corrected to 2-8 / 2-4 (About, score page, detail page marker). Cell line menus on the home page (text and file upload) and results page list only cell lines with data for the TF(s) being searched (`includes/cell_filter.html`, `tf_cells_*.json`). |
