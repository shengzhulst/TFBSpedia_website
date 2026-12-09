# The Django part for TFBSpedia database

## Dependencies:

django==4.2.8

gunicorn==21.2.0

whitenoise==6.6.0

python-dotenv==1.0.1

django-admin-soft-dashboard

psycopg2-binary

djangorestframework

markdown 
      
django-filter  

## Manual Build 

> Install modules via `VENV`  

```bash
$ pip install virtualenv
$ virtualenv env
$ source env/bin/activate
$ pip install -r requirements.txt
```

<br />

> `Set Up Database`

```bash
$ python manage.py makemigrations
$ python manage.py migrate
```

<br />

> `Start the App`

```bash
$ python manage.py runserver
```

At this point, the app runs at `http://127.0.0.1:8000/`. 

<br />

---


---

## Running in production

Step-by-step instructions for updating the live server are in
[instruction/server_deployment.md](instruction/server_deployment.md);
development notes are in [CLAUDE.md](CLAUDE.md).

```bash
gunicorn --config gunicorn-cfg.py core.wsgi
```

`gunicorn-cfg.py` runs threaded workers (3 workers x 8 threads by default; set
`WEB_CONCURRENCY` / `GUNICORN_THREADS` to change). Do not run the site with a
single `sync` worker: it serves one request at a time and kills any request
longer than 30 seconds, which freezes the site during a download and breaks
large downloads part way.

### Indexes the site depends on

Run once per database (safe to re-run; each takes minutes, not hours):

```bash
psql -U postgres -d tfbspedia_human -f instruction/sql_index_for_downloads.sql
psql -U postgres -d tfbspedia_human -f instruction/sql_index_for_search.sql
psql -U postgres -d tfbspedia_mouse -f instruction/sql_index_for_downloads.sql
psql -U postgres -d tfbspedia_mouse -f instruction/sql_index_for_search.sql
# cell-line searches; needs 14 GB free on human while it builds, about 1 GB net
psql -U postgres -d tfbspedia_human -f instruction/sql_index_for_cell_search.sql
psql -U postgres -d tfbspedia_mouse -f instruction/sql_index_for_cell_search.sql
# list of duplicated regions, so each is shown once; re-run after loading a new database
psql -U postgres -d tfbspedia_human -f instruction/sql_duplicate_regions.sql
psql -U postgres -d tfbspedia_mouse -f instruction/sql_duplicate_regions.sql
python instruction/check_database_compatibility.py   # confirms they are there
```

### Download cache

CSV downloads are built once into `download_cache/` (override with
`DOWNLOAD_CACHE_DIR`) and served from there afterwards, which is what makes
repeat downloads instant and interrupted ones resumable. The directory must be
writable by the web server. It is capped at 5 GB (`DOWNLOAD_CACHE_MAX_BYTES`)
and cleans itself up.

**After loading a new database, empty it** (`rm -rf download_cache/*`) and
restart gunicorn, otherwise downloads and result counts from the old data keep
being served.

### Reverse proxy

The proxy in front (Apache or nginx) should allow a response to stay idle for at
least 120 seconds, e.g. `ProxyTimeout 300` for Apache or
`proxy_read_timeout 300s;` for nginx. Full URLs written by the API use
`SITE_URL` (default `https://tfbspedia.dcmb.med.umich.edu`).
