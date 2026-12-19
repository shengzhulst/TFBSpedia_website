# Updating the live server

How to bring https://tfbspedia.dcmb.med.umich.edu up to date with the changes
made in December 2026 (guide Tasks 9-14). Everything here was run and tested on
a local copy of both databases; none of it has been run on the server yet.

The steps are in order. The site can stay up until step 5.

## What you need

| | Needed | Notes |
|---|---|---|
| Disk, while updating | 17 GB free | the largest single step needs 14 GB |
| Disk, afterwards | about 4 GB more than today, plus the download cache | cache is capped at 5 GB |
| CPU | 6 cores is enough | 3 web workers, the rest for PostgreSQL |
| Time | about 15 minutes | almost all of it is step 2 on the human database |

## 1. Get the code

```bash
cd /path/to/TFBSpedia_website
git pull
```

No new Python packages and no Django migrations.

Task 12 (TF summary, BED upload, example files, home page overview, quick
tour) needs nothing beyond this pull and the restart in step 5: its data files
come with the code, in `staticfiles/documents/`:

| File | Used for | Rebuild with |
|---|---|---|
| `tf_cells_human.json`, `tf_cells_mouse.json` | which cell lines each TF has data in, for the cell line menu | `python instruction/make_tf_summaries.py --cells-only` (after a new database; under a minute) |
| `tf_summary_human.json`, `tf_summary_mouse.json` | figures in the TF summary | `python instruction/make_tf_summaries.py` (after a new database; about 20 minutes for human) |
| `tf_motifs.json` | JASPAR and HOCOMOCO sequence logos | `python instruction/make_tf_motifs.py` (needs internet; only for a new motif release) |
| `database_overview.json` | experiment counts in the home page overview | edit by hand |
| `examples/` | example upload files | edit by hand |

If the site does not run from the repository folder, copy these files as well.

## 2. Update both databases

Run each script against human, then mouse. All are safe to run twice.

```bash
for db in tfbspedia_human tfbspedia_mouse; do
    psql -U postgres -d $db -f instruction/sql_index_for_downloads.sql
    psql -U postgres -d $db -f instruction/sql_index_for_search.sql
    psql -U postgres -d $db -f instruction/sql_index_for_cell_search.sql
    psql -U postgres -d $db -f instruction/sql_duplicate_regions.sql
done
```

| Script | What it does | Human: time / disk |
|---|---|---|
| `sql_index_for_downloads.sql` | Indexes for TF searches and downloads. Probably there already; the script skips what exists. | minutes / 0 if present |
| `sql_index_for_search.sql` | Index for region and chromosome searches. | 1 min / +2 GB |
| `sql_index_for_cell_search.sql` | Index for searches with a cell line. Builds one index (14 GB), then drops the two it replaces (13 GB). | 6 min / +1 GB net |
| `sql_duplicate_regions.sql` | Small table listing regions stored more than once, so each is shown once. **The site will not work without it.** | 1 min / 7 MB |

Mouse takes about a tenth of the time and space.

## 3. Check the databases

```bash
python instruction/check_database_compatibility.py
```

It must end with `PASSED`. If it names a missing index or table, run the script
it points to.

## 4. Prepare the download cache

Downloads are built once into `download_cache/` in the project folder and
served from there. The account that runs gunicorn must be able to write to it:

```bash
mkdir -p download_cache
chown <gunicorn user> download_cache     # only if gunicorn runs as another user
```

To keep it somewhere else, set the environment variable `DOWNLOAD_CACHE_DIR`.

## 5. Restart the site with the new gunicorn settings

```bash
gunicorn --config gunicorn-cfg.py core.wsgi
```

This is the step that fixes the crash with several downloads at once. If the
site is started by systemd, supervisor or a script, change that command so it
uses `--config gunicorn-cfg.py` and drops any `--workers`, `--worker-class` or
`--timeout` options of its own, then restart the service.

The config listens on `0.0.0.0:5005`. If the proxy forwards to another
address, set `GUNICORN_BIND`, for example `GUNICORN_BIND=127.0.0.1:8000`.

## 6. Check the proxy timeout

If the Apache or nginx in front of gunicorn gives up after 60 seconds or less,
raise it:

- Apache: `ProxyTimeout 300`
- nginx: `proxy_read_timeout 300s;`

## 7. Confirm it worked

Open these in a browser:

| Check | Expected |
|---|---|
| Search `FOXP3`, human | 25 rows on the first page, 16,285 entries |
| Search `CTCF`, human, cell line K-562, ChIP-seq | results in about a second |
| "Download All Results" for `ESR1` in two tabs at once | both finish; a second click afterwards is instant |
| `/api/v1/regions/?tf=ESR1` | links in the answer start with `https://tfbspedia.dcmb.med.umich.edu` |
| `/about/` | new text, citation and contacts |
| Search `CTCF`, human | a summary above the results: two motif logos, tiles and four charts; its "Binding regions" equals the number of results |
| Search `ZNF146`, human | the summary carries a yellow note about repetitive elements |
| Home page, File Upload, "Use this file" on the BED example, then Upload & Search | 3,154 results |
| Home page: type `FOXP3`, open Advanced Search Options | the cell line menu lists 14 cell lines, with a line saying so; clear the box and it lists all 1,088 |
| `/about/` and any region's detail page | confident score range reads 2-8 (human), 2-4 (mouse) |
| Home page in a private window | the quick tour starts by itself; "Quick tour" in the top bar starts it again |

## Settings you can change

All are environment variables; none is required.

| Variable | Default | Meaning |
|---|---|---|
| `SITE_URL` | `https://tfbspedia.dcmb.med.umich.edu` | address written into API answers |
| `GUNICORN_BIND` | `0.0.0.0:5005` | address gunicorn listens on |
| `WEB_CONCURRENCY` | 3 | gunicorn worker processes |
| `GUNICORN_THREADS` | 8 | threads per worker |
| `DOWNLOAD_CACHE_DIR` | `download_cache/` | where prepared CSV files are kept |
| `DOWNLOAD_CACHE_MAX_BYTES` | 5 GB | size at which old files are removed |

## After loading a new database

`instruction/load_new_database.sh` now runs the four SQL scripts and empties
the download cache itself. If you load a database any other way, repeat steps
2 and 3, then:

```bash
rm -rf download_cache/*
```

and restart gunicorn. Otherwise totals and files from the old data keep being
served.

Also rebuild the TF summaries (`python instruction/make_tf_summaries.py`) and
the home page figures (`python instruction/make_database_stats.py`); both read
the database and write files under `staticfiles/documents/`.

## Going back

- Code: `git checkout <previous commit>` and restart.
- The old code works with the updated databases, except that searches with a
  cell line are slow without the two indexes step 2 dropped. To restore them:

```sql
CREATE INDEX tf_evidence_cell_idx ON tf_evidence (cell_id, tf_id);
CREATE INDEX tf_evidence_tf_idx   ON tf_evidence (tf_id, cell_id, region_id);
```
