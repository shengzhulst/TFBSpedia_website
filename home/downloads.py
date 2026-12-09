"""
CSV downloads of search results.

A download is unbounded -- a single TF such as ESR1 matches 1.8 million regions
and produces a 66 MB file that takes the database tens of seconds to assemble.
Tying that work to one HTTP request made downloads fragile in three ways:

  * a dropped connection threw the work away, and the browser could not resume
    because the response had no length and no support for Range requests;
  * every repeat of a popular download cost the same tens of seconds again;
  * each download in flight held a web worker and a database cursor for its
    whole duration, so a few at once starved the rest of the site.

So the file is built once, by a background thread, into a cache directory, and
requests only ever read that file:

  first request   starts the build and streams the file while it grows, so
                  bytes still reach the browser within a second;
  same query,     attaches to the build already running (in this or another
  concurrently    worker process) rather than starting a second one;
  later requests  are served straight from disk, with Content-Length and Range
                  support, so they are instant and an interrupted one resumes.

A build carries on if the client that started it goes away, which means that
retrying after a failed download finds the file finished or nearly so.

Coordination between worker processes is by flock on files in the cache
directory, so it needs no extra service.  flock is released by the kernel when a
process dies, which is how a build that was killed half way is detected.
"""

import csv
import fcntl
import hashlib
import io
import json
import os
import re
import threading
import time
import traceback
from pathlib import Path

from django.conf import settings
from django.db import connections
from django.http import HttpResponse, StreamingHttpResponse

CSV_HEADER = ['Chromosome', 'Start', 'End', 'ID', 'Confident_Score', 'Important_Score']

# IDs taken from the ID cursor, and rows fetched, per round trip.  Keeping this
# small is what makes the row query a nested loop of index scans, which starts
# returning immediately, rather than a hash join that has to scan the 66M row
# position table and both score tables before emitting anything.
CHUNK_SIZE = 10000

# Bytes handed to the web server at a time.  Rows used to be yielded one by one,
# which cost a write to the socket per row -- 1.8 million of them for ESR1.
READ_SIZE = 256 * 1024

# How often a response waiting on a build looks for more of the file.
POLL_SECONDS = 0.2

# A response gives up on a build that has not grown for this long.  Only a
# backstop: a dead build is normally noticed at once through its lock.
STALL_SECONDS = 180

# How long a request waits for a build's first query before answering.  Long
# enough to report a bad query as an error page instead of a broken file.
START_WAIT_SECONDS = 20

# How long a resume (Range) request waits for a build that is still running
# before falling back to sending the file from the beginning.
RESUME_WAIT_SECONDS = 20


class DownloadBusy(Exception):
    """Too many files are being built at once; the client should retry."""


class DownloadFailed(Exception):
    """The build this response was reading from died before finishing."""


# --------------------------------------------------------------------------
# Cache directory
# --------------------------------------------------------------------------

def _cache_dir():
    path = Path(settings.DOWNLOAD_CACHE_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _paths(key):
    base = _cache_dir()
    return base / f'{key}.csv', base / f'{key}.part', base / f'{key}.lock'


def cache_key(db_alias, ids_sql, ids_params, chromosome=None):
    """
    Name of the cached file for one query.

    Derived from the SQL itself, so anything that changes which rows come out
    changes the name.  DOWNLOAD_CACHE_VERSION is in there so that a reloaded
    database can be told apart from the one the cached files were built from.
    """
    payload = json.dumps(
        [settings.DOWNLOAD_CACHE_VERSION, db_alias, ids_sql,
         [str(p) for p in ids_params], chromosome or ''],
        sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:40]


class _DirLock:
    """
    Short exclusive lock on the whole cache directory.

    Held only while deciding who builds a file and while tidying up, never
    during a build.  It is what makes deleting a per-file lock safe: nobody can
    be half way through taking that lock while the tidy-up removes it.
    """

    def __enter__(self):
        self.fd = os.open(_cache_dir() / '.lock', os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)  # closing releases the flock


def _try_lock(path):
    """Take an exclusive flock on path without waiting; return the fd or None."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _tidy_cache(keep_key):
    """
    Drop cached files that are too old, the least recently served ones beyond
    the size limit, and the remains of builds that died.  Caller holds _DirLock.
    """
    base = _cache_dir()
    now = time.time()
    max_age = settings.DOWNLOAD_CACHE_MAX_AGE_DAYS * 86400

    finished = []
    for path in base.glob('*.csv'):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        # mtime is refreshed every time the file is served.
        if now - stat.st_mtime > max_age and path.stem != keep_key:
            path.unlink(missing_ok=True)
        else:
            finished.append((stat.st_mtime, stat.st_size, path))

    total = sum(size for _, size, _ in finished)
    for _, size, path in sorted(finished):
        if total <= settings.DOWNLOAD_CACHE_MAX_BYTES:
            break
        if path.stem == keep_key:
            continue
        path.unlink(missing_ok=True)
        total -= size

    # A .part or .lock whose lock can be taken belongs to no running build.
    for path in list(base.glob('*.part')) + list(base.glob('*.lock')):
        key = path.stem
        if key == keep_key:
            continue
        if path.suffix == '.lock' and ((base / f'{key}.csv').exists()
                                       or (base / f'{key}.part').exists()):
            continue
        fd = _try_lock(base / f'{key}.lock')
        if fd is None:
            continue
        try:
            (base / f'{key}.part').unlink(missing_ok=True)
            if not (base / f'{key}.csv').exists():
                (base / f'{key}.lock').unlink(missing_ok=True)
        finally:
            os.close(fd)


# --------------------------------------------------------------------------
# Building a file
# --------------------------------------------------------------------------

class _Job:
    def __init__(self, key):
        self.key = key
        self.started = threading.Event()   # first query accepted, or failed
        self.error = None


# Builds running in this process: key -> _Job.
_jobs = {}
_jobs_guard = threading.Lock()


def _rows_sql(chromosome=None):
    """SQL returning the CSV columns for one chunk of "TFBS_position" IDs."""
    return f'''
        SELECT p."seqnames", p."start", p."end", p."ID",
               c."confident_score", i."importance_score"
        FROM "TFBS_position" p
        LEFT JOIN "tfbs_confident_score"  c ON c."id" = p."ID"
        LEFT JOIN "tfbs_importance_score" i ON i."id" = p."ID"
        WHERE p."ID" = ANY(%s)
        {'AND p."seqnames" = %s' if chromosome else ''}
        ORDER BY p."ID"
    '''


def _csv_blocks(db_alias, ids_sql, ids_params, chromosome, on_started):
    """
    Yield the CSV body (no header) as blocks of bytes, one per chunk of IDs.

    Deliberately two phases.  A server-side cursor walks the matching IDs in ID
    order, and each chunk of them is resolved to positions and scores by its own
    small query -- a single joined query over a million IDs is planned as hash
    joins over the full tables and returns nothing at all for half a minute.

    Regions sharing exact coordinates are collapsed to one row, matching what
    the paginated search reports.  Such regions are usually but not always
    neighbours in ID order, so the coordinates seen so far are tracked in full;
    packing each one into a single int keeps that to a few tens of MB even for
    the largest TF.
    """
    rows_sql = _rows_sql(chromosome)
    rows_params_tail = [chromosome] if chromosome else []

    id_cursor = connections[db_alias].chunked_cursor()
    id_cursor.itersize = CHUNK_SIZE
    try:
        id_cursor.execute(f'SELECT "ID" FROM ({ids_sql}) src ORDER BY "ID"', ids_params)
        on_started()

        seen = set()
        chromosome_ids = {}
        with connections[db_alias].cursor() as cursor:
            while True:
                ids = [row[0] for row in id_cursor.fetchmany(CHUNK_SIZE)]
                if not ids:
                    break
                cursor.execute(rows_sql, [ids] + rows_params_tail)
                buffer = io.StringIO()
                writer = csv.writer(buffer)
                for seqnames, start, end, tfbs_id, confident, important in cursor.fetchall():
                    chromosome_id = chromosome_ids.setdefault(seqnames, len(chromosome_ids))
                    coordinates = (chromosome_id << 64) | (start << 32) | end
                    if coordinates in seen:
                        continue
                    seen.add(coordinates)
                    writer.writerow([
                        seqnames, start, end, tfbs_id,
                        '' if confident is None else confident,
                        '' if important is None else important,
                    ])
                block = buffer.getvalue()
                if block:
                    yield block.encode('utf-8')
    finally:
        try:
            id_cursor.close()
        except Exception:
            # Closing a cursor whose query failed raises again, which would
            # replace the error that explains what actually went wrong.
            pass


def _header_bytes():
    buffer = io.StringIO()
    csv.writer(buffer).writerow(CSV_HEADER)
    return buffer.getvalue().encode('utf-8')


def _build(job, lock_fd, db_alias, ids_sql, ids_params, chromosome):
    """Thread body: write the file, then publish it under its final name."""
    final, part, _ = _paths(job.key)
    try:
        with open(part, 'ab') as out:
            for block in _csv_blocks(db_alias, ids_sql, ids_params, chromosome,
                                     job.started.set):
                out.write(block)
                out.flush()   # so responses following the file see it at once
        # Atomic: a reader sees either no finished file or all of it.
        os.replace(part, final)
    except Exception as exc:
        job.error = exc
        print(f'[download] build {job.key} failed: {exc}')
        traceback.print_exc()
        part.unlink(missing_ok=True)
    finally:
        job.started.set()
        # This thread has its own database connection; nothing else closes it.
        connections.close_all()
        with _jobs_guard:
            _jobs.pop(job.key, None)
        os.close(lock_fd)


def _ensure_build(key, db_alias, ids_sql, ids_params, chromosome):
    """
    Make sure the file for key exists or is being built.

    Returns the _Job when this call started the build, else None (the file is
    already finished, or another request or process is building it).
    """
    final, part, lock = _paths(key)
    if final.exists():
        return None
    with _jobs_guard:
        if key in _jobs:
            return None

        with _DirLock():
            if final.exists():
                return None
            lock_fd = _try_lock(lock)
            if lock_fd is None:
                return None            # another worker process is building it
            try:
                if len(_jobs) >= settings.DOWNLOAD_MAX_CONCURRENT_BUILDS:
                    raise DownloadBusy()
                _tidy_cache(keep_key=key)
                # A fresh file, never a truncated old one: a response still
                # reading the leftovers of a dead build must not see them change.
                part.unlink(missing_ok=True)
                with open(part, 'wb') as out:
                    out.write(_header_bytes())
            except BaseException:
                os.close(lock_fd)
                raise

        job = _Job(key)
        _jobs[key] = job
        threading.Thread(
            target=_build, name=f'download-{key[:8]}', daemon=True,
            args=(job, lock_fd, db_alias, ids_sql, list(ids_params), chromosome),
        ).start()
        return job


def _build_alive(key):
    """Whether some thread, in any worker process, is still building key."""
    with _jobs_guard:
        if key in _jobs:
            return True
    _, _, lock = _paths(key)
    with _DirLock():
        fd = _try_lock(lock)
    if fd is None:
        return True
    os.close(fd)
    return False


# --------------------------------------------------------------------------
# Serving a file
# --------------------------------------------------------------------------

def _read_file(path, start, length):
    with open(path, 'rb') as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(READ_SIZE, remaining))
            if not chunk:
                return
            remaining -= len(chunk)
            yield chunk


def _follow_build(key):
    """
    Yield the file for key from its first byte while it is still being built,
    finishing when the build does.
    """
    final, part, _ = _paths(key)
    position = 0
    last_growth = time.monotonic()
    handle = None
    try:
        while True:
            if handle is None:
                try:
                    handle = open(part, 'rb')
                    handle.seek(position)
                except FileNotFoundError:
                    handle = None

            chunk = handle.read(READ_SIZE) if handle else b''
            if chunk:
                position += len(chunk)
                last_growth = time.monotonic()
                yield chunk
                continue

            if final.exists():
                # Finish from the published file rather than the handle above,
                # which could belong to an earlier build that died.
                size = final.stat().st_size
                yield from _read_file(final, position, size - position)
                return

            if not _build_alive(key):
                if final.exists():
                    continue          # it finished between the two checks
                raise DownloadFailed(f'build {key} stopped before finishing')
            if time.monotonic() - last_growth > STALL_SECONDS:
                raise DownloadFailed(f'build {key} stalled')
            time.sleep(POLL_SECONDS)
    finally:
        if handle:
            handle.close()


_RANGE_RE = re.compile(r'^bytes=(\d*)-(\d*)$')


def _parse_range(header, size):
    """
    Resolve a Range header against a file of size bytes.

    Returns (start, end) inclusive, None when the header should be ignored, or
    False when it cannot be satisfied.  Multi-range requests are ignored, which
    HTTP allows; browsers resuming a download never send them.
    """
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    first, last = match.groups()
    if first == '' and last == '':
        return None
    if first == '':                       # "bytes=-500": the final 500 bytes
        length = int(last)
        if length == 0:
            return False
        return max(size - length, 0), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or start > end:
        return False
    return start, min(end, size - 1)


def _finished_response(request, key, filename):
    final, _, _ = _paths(key)
    size = final.stat().st_size
    etag = f'"{key}"'
    try:
        os.utime(final)                   # marks it recently used for _tidy_cache
    except OSError:
        pass

    byte_range = None
    range_header = request.META.get('HTTP_RANGE')
    if_range = request.META.get('HTTP_IF_RANGE')
    # If-Range guards a resume: a different validator means the partial file
    # the browser holds is from another version, so it gets the whole file.
    if range_header and (not if_range or if_range.strip() == etag):
        byte_range = _parse_range(range_header, size)

    if byte_range is False:
        response = HttpResponse(status=416)
        response['Content-Range'] = f'bytes */{size}'
    elif byte_range:
        start, end = byte_range
        response = StreamingHttpResponse(
            _read_file(final, start, end - start + 1), status=206,
            content_type='text/csv')
        response['Content-Range'] = f'bytes {start}-{end}/{size}'
        response['Content-Length'] = str(end - start + 1)
    else:
        response = StreamingHttpResponse(
            _read_file(final, 0, size), content_type='text/csv')
        response['Content-Length'] = str(size)

    _common_headers(response, etag, filename)
    return response


def _common_headers(response, etag, filename):
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['ETag'] = etag
    response['Accept-Ranges'] = 'bytes'
    # Ask a proxy in front not to hold the body back until it is complete.
    response['X-Accel-Buffering'] = 'no'


def serve_region_csv(request, db_alias, ids_sql, ids_params, filename, chromosome=None):
    """
    Respond with a CSV attachment holding one row per region selected by
    ids_sql, a query returning "TFBS_position" IDs.
    """
    key = cache_key(db_alias, ids_sql, ids_params, chromosome)
    final, _, _ = _paths(key)

    if not final.exists():
        try:
            job = _ensure_build(key, db_alias, ids_sql, ids_params, chromosome)
        except DownloadBusy:
            response = HttpResponse(
                'The server is preparing several large downloads at the moment. '
                'Please try again in a minute.',
                status=503, content_type='text/plain')
            response['Retry-After'] = '60'
            return response

        if job is not None:
            # Wait for the first query so that one the database rejects (a
            # chromosome that does not exist, say) is an error page and not a
            # file that breaks off after its header.
            job.started.wait(START_WAIT_SECONDS)
            if job.error is not None:
                return HttpResponse(
                    'This download could not be prepared. Please check the search '
                    'terms and try again.', status=400, content_type='text/plain')

        # A browser resuming needs the finished file, whose length is known.
        # The build kept going after the earlier attempt broke off, so it is
        # usually done or close; otherwise the file is sent from the start.
        if request.META.get('HTTP_RANGE'):
            deadline = time.monotonic() + RESUME_WAIT_SECONDS
            while (not final.exists() and time.monotonic() < deadline
                   and _build_alive(key)):
                time.sleep(POLL_SECONDS)

    try:
        return _finished_response(request, key, filename)
    except FileNotFoundError:
        pass    # not finished yet (or tidied away this instant): follow the build

    response = StreamingHttpResponse(_follow_build(key), content_type='text/csv')
    _common_headers(response, f'"{key}"', filename)
    return response
