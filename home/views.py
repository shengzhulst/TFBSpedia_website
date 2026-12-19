from django.shortcuts import render, redirect
from django.db import connections, DatabaseError
from django.conf import settings
from django.core.cache import cache
import re, traceback, io, json, pickle, hashlib
from rest_framework import viewsets, status
from rest_framework.response import Response
from .serializers import TFBSSerializer
import csv
from django.http import HttpResponse
from django.contrib import messages
from django.urls import reverse
from .downloads import serve_region_csv
from . import tf_summary
from django.http import JsonResponse
import os

# Module-level cache: maps (species, cell_tissue) -> [id, id, ...]
# Only populated on first access for each (species, cell_tissue) pair.
_cell_line_ids_cache = {}

def load_cell_line_ids(species, cell_tissue=None):
    """
    Load the list of TFBS IDs for a given species and cell tissue name.

    Individual files live at:
        staticfiles/documents/cell_lines_ID_{species}/{cell_tissue}.csv

    Each file has a single column named "ID".  Results are cached so each
    file is read at most once per process.

    Returns a list of integer IDs, or [] if the file does not exist.
    """
    cache_key = (species, cell_tissue)
    if cache_key in _cell_line_ids_cache:
        return _cell_line_ids_cache[cache_key]

    ids = []
    if cell_tissue:
        csv_path = os.path.join(
            'staticfiles', 'documents',
            f'cell_lines_ID_{species}', f'{cell_tissue}.csv'
        )
        if os.path.exists(csv_path):
            with open(csv_path, 'r', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    raw = row.get('ID', '').strip()
                    try:
                        ids.append(int(raw))
                    except ValueError:
                        continue

    _cell_line_ids_cache[cache_key] = ids
    return ids

# Module-level cache for TF count data: species -> {(cell_tissue, tf_name): {'all': n, 'chip': n, 'predicted': n}}
_tf_count_cache = {}

def load_tf_count_data(species):
    """
    Load cell_tissue + TF_name -> count mapping.

    Strategy (fastest first):
      1. In-memory cache  — instant, per-process lifetime
      2. Pickle file      — ~10-50x faster than CSV parsing; auto-rebuilt when CSV is newer
      3. CSV file         — fallback; result is saved as pickle for next time
    """
    if species in _tf_count_cache:
        return _tf_count_cache[species]

    csv_path = os.path.join('staticfiles', 'documents', f'cell_line_TF_count_{species}.csv')
    pkl_path = os.path.join('staticfiles', 'documents', f'cell_line_TF_count_{species}.pkl')

    # Try pickle if it exists and is not older than the CSV
    if os.path.exists(pkl_path):
        csv_mtime = os.path.getmtime(csv_path) if os.path.exists(csv_path) else 0
        if os.path.getmtime(pkl_path) >= csv_mtime:
            try:
                with open(pkl_path, 'rb') as f:
                    mapping = pickle.load(f)
                _tf_count_cache[species] = mapping
                print(f'[TF count] Loaded from pickle: {pkl_path}')
                return mapping
            except Exception as e:
                print(f'[TF count] Pickle load failed ({e}), falling back to CSV')

    # Build from CSV
    mapping = {}
    if os.path.exists(csv_path):
        print(f'[TF count] Loading CSV: {csv_path}')
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Use `or ''` so that None values (DictReader uses None for
                # missing/short rows) are treated as empty strings, not crash.
                cell_tissue = (row.get('cell_tissue') or '').strip()
                tfbs = (row.get('TFBS') or '').strip()
                predicted_tfbs = (row.get('predicted_TFBS') or '').strip()
                try:
                    count = int((row.get('count_of_id') or '0').strip())
                except ValueError:
                    continue

                if cell_tissue and tfbs:
                    key = (cell_tissue, tfbs)
                    entry = mapping.setdefault(key, {'all': 0, 'chip': 0, 'predicted': 0})
                    entry['chip'] += count
                    entry['all'] += count

                if cell_tissue and predicted_tfbs:
                    key = (cell_tissue, predicted_tfbs)
                    entry = mapping.setdefault(key, {'all': 0, 'chip': 0, 'predicted': 0})
                    entry['predicted'] += count
                    entry['all'] += count

        # Persist as pickle so the next startup skips CSV parsing entirely
        try:
            with open(pkl_path, 'wb') as f:
                pickle.dump(mapping, f, protocol=pickle.HIGHEST_PROTOCOL)
            print(f'[TF count] Pickle saved: {pkl_path}')
        except Exception as e:
            print(f'[TF count] Warning: could not save pickle ({e})')

    _tf_count_cache[species] = mapping
    return mapping

def get_tf_count_from_csv(species, cell_tissue, tf_name, tfbs_type='all'):
    """Return count from CSV for a given species, cell_tissue, tf_name, and tfbs_type."""
    mapping = load_tf_count_data(species)
    counts = mapping.get((cell_tissue, tf_name), {'all': 0, 'chip': 0, 'predicted': 0})
    return counts.get(tfbs_type, 0)

# Module-level cache for the home page summary statistics: species -> dict/None
_database_stats_cache = {}

def load_database_stats(species):
    """
    Load the pre-computed "Database at a glance" statistics for one species.

    Built by instruction/make_database_stats.py, which aggregates tens of
    millions of rows -- far too slow to do per request.  Returns None when the
    file is missing so the home page simply omits the section.
    """
    if species in _database_stats_cache:
        return _database_stats_cache[species]

    path = os.path.join('staticfiles', 'documents', f'database_stats_{species}.json')
    stats = None
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                stats = json.load(f)
        except (OSError, ValueError) as e:
            print(f'[stats] could not read {path}: {e}')
    else:
        print(f'[stats] {path} not found; run instruction/make_database_stats.py')

    _database_stats_cache[species] = stats
    return stats

# --------------------------------------------------------------------------
# Joint TF x cell line x assay filtering
#
# The legacy tables cannot express "this TF, in this cell line": TFBS_name has
# no cell column and TFBS_cell_or_tissue has no TF column, so selecting both
# only ever meant "a region this TF binds somewhere" AND "a region seen in this
# cell line for some TF" -- which returns regions where the TF was never
# observed in that cell line at all.  tf_evidence carries TF, cell and assay on
# one row, so the conditions can be required together.
# --------------------------------------------------------------------------

# tf_evidence.evidence: 'b' is a site measured by ChIP-seq, 'p' one predicted
# from a motif in open chromatin -- the two options the TFBS type filter offers.
EVIDENCE_FOR_TFBS_TYPE = {'chip': 'b', 'predicted': 'p'}


# Answers to queries whose result only changes when a database is reloaded:
# totals, and the small name lookups below.
#
# The results table asks for the total with every page it loads, and for the
# large filters counting is the expensive part of the request -- seconds, where
# fetching the 25 rows takes milliseconds.  So each answer is kept twice: in
# this dict for the life of the worker process, and in Django's cache (files
# under DOWNLOAD_CACHE_DIR, see settings.CACHES) so that other workers and
# later restarts do not have to work it out again.
_query_cache = {}
_QUERY_CACHE_LIMIT = 5000


def _cached_query(db_alias, sql, params):
    """First row of a query, remembered.  Only for data that does not change."""
    key = (db_alias, sql, repr(params))    # repr: a parameter may be a list
    if key in _query_cache:
        return _query_cache[key]

    shared_key = 'q:' + hashlib.sha256(
        json.dumps([settings.DOWNLOAD_CACHE_VERSION, db_alias, sql,
                    [str(p) for p in params]]).encode('utf-8')).hexdigest()
    row = None
    try:
        row = cache.get(shared_key)
    except Exception as exc:          # an unwritable cache must not break search
        print(f'[cache] read failed: {exc}')
    if row is None:
        with connections[db_alias].cursor() as cursor:
            cursor.execute(sql, params)
            row = tuple(cursor.fetchone())
        try:
            cache.set(shared_key, row, None)
        except Exception as exc:
            print(f'[cache] write failed: {exc}')

    if len(_query_cache) >= _QUERY_CACHE_LIMIT:
        _query_cache.clear()
    _query_cache[key] = row
    return row


def _cached_count(db_alias, sql, params):
    return _cached_query(db_alias, sql, params)[0]


def _resolve_tf_ids(db_alias, tf_names):
    """
    tf_dictionary IDs for the given names, through the alias table as well: the
    legacy tables use labels the v2 dictionaries sometimes carry only as an
    alias.
    """
    placeholders = ','.join(['%s'] * len(tf_names))
    return list(_cached_query(db_alias, f"""
        SELECT COALESCE(array_agg(DISTINCT "tf_id" ORDER BY "tf_id"), '{{}}') FROM (
            SELECT "tf_id" FROM "tf_dictionary" WHERE "tf_symbol" IN ({placeholders})
            UNION
            SELECT "tf_id" FROM "tf_alias"
            WHERE upper("raw_name") IN ({placeholders}) AND "tf_id" IS NOT NULL
        ) ids
    """, list(tf_names) + [name.upper() for name in tf_names])[0])


def _resolve_cell_ids(db_alias, cell_line):
    """cell_dictionary IDs for a cell line or tissue label, or an alias of one."""
    return list(_cached_query(db_alias, """
        SELECT COALESCE(array_agg(DISTINCT "cell_id" ORDER BY "cell_id"), '{}') FROM (
            SELECT "cell_id" FROM "cell_dictionary" WHERE "cell_label" = %s
            UNION
            SELECT "cell_id" FROM "cell_alias"
            WHERE upper("raw_cell") = upper(%s) AND "cell_id" IS NOT NULL
        ) ids
    """, [cell_line, cell_line])[0])


def _not_duplicate(id_column):
    """
    SQL condition that drops the extra copies of a region.

    "TFBS_position" stores some regions several times over -- the same
    coordinates, TFs, cell lines and evidence under different IDs.
    "tfbs_duplicate_region" lists every copy but the first
    (instruction/sql_duplicate_regions.sql), and every search and download
    leaves those IDs out, so a region is listed and counted once.

    It has to happen inside the query.  Hiding repeats after a page of 25 had
    been fetched left pages nearly empty: FOXP3's first page showed 3 rows.
    """
    return (f'NOT EXISTS (SELECT 1 FROM "tfbs_duplicate_region" dup '
            f'WHERE dup."ID" = {id_column})')


# A region-ID query that matches nothing, for names that resolve to nothing.
NO_REGION_IDS_SQL = 'SELECT NULL::integer AS "ID" WHERE false'


def joint_region_ids_sql(db_alias, tf_names=None, cell_line=None, tfbs_type='all',
                         id_range=None):
    """
    Build a subquery selecting region IDs that satisfy every supplied filter on
    the same piece of evidence, plus its parameters.

    Names are resolved to dictionary IDs here, ahead of the query, and passed in
    as plain values.  Leaving the lookups in as subqueries hid from the planner
    which TF and cell were meant: it could not tell CTCF in K-562 from an
    average pair, gave up on the (tf_id, cell_id, region_id) index and took ten
    seconds over what is a 50 ms index-only scan.

    id_range, an inclusive (low, high) pair of region IDs, narrows the scan to
    part of tf_evidence.  The table is partitioned on region_id, so this is what
    confines a search within one chromosome to that chromosome's partition.

    Returns (None, None) when there is nothing to filter on.
    """
    conditions, params = [], []

    if tf_names:
        tf_ids = _resolve_tf_ids(db_alias, tf_names)
        if not tf_ids:
            return NO_REGION_IDS_SQL, []
        conditions.append('e."tf_id" = ANY(%s)')
        params.append(tf_ids)

    if cell_line:
        cell_ids = _resolve_cell_ids(db_alias, cell_line)
        if not cell_ids:
            return NO_REGION_IDS_SQL, []
        conditions.append('e."cell_id" = ANY(%s)')
        params.append(cell_ids)

    evidence = EVIDENCE_FOR_TFBS_TYPE.get(tfbs_type)
    if evidence:
        conditions.append('e."evidence" = %s')
        params.append(evidence)

    if not conditions:
        return None, None

    if id_range:
        conditions.append('e."region_id" BETWEEN %s AND %s')
        params += list(id_range)

    # Copies of a region are dropped after DISTINCT, not before: a region has
    # several evidence rows, and checking each ID once is a third of the work.
    sql = ('SELECT ev."ID" FROM ('
           'SELECT DISTINCT e."region_id" AS "ID" FROM "tf_evidence" e WHERE '
           + ' AND '.join(conditions) + ') ev WHERE ' + _not_duplicate('ev."ID"'))
    return sql, params


def _page_window(request):
    """(offset, limit) asked for by the results table, within sane bounds."""
    source = getattr(request, 'query_params', None)
    if source is None:
        source = request.GET if request is not None else {}
    try:
        offset = int(source.get('start', 0) or 0)
        limit = int(source.get('length', 25) or 25)
    except (TypeError, ValueError):
        offset, limit = 0, 25
    return max(offset, 0), min(max(limit, 1), 1000)


def _location_condition(chromosome, start, end, alias=''):
    """
    WHERE fragment and parameters for regions lying inside one interval; a None
    start or end means the whole chromosome.

    '"start" <= end' is implied by '"end" <= end' and changes no result.  It is
    there for the planner: with it the ("seqnames", "start", ...) index is read
    only between the interval's two edges, instead of from its left edge to the
    end of the chromosome.
    """
    prefix = f'{alias}.' if alias else ''
    if start is None or end is None:
        return f'{prefix}"seqnames" = %s', [chromosome]
    return (f'({prefix}"seqnames" = %s AND {prefix}"start" >= %s '
            f'AND {prefix}"start" <= %s AND {prefix}"end" <= %s)',
            [chromosome, start, end, end])


def _locations_condition(locations, alias=''):
    """_location_condition for several intervals, any of which may match."""
    branches, params = [], []
    for chromosome, start, end in locations:
        branch, branch_params = _location_condition(chromosome, start, end, alias)
        branches.append(branch)
        params += branch_params
    return '(' + ' OR '.join(branches) + ')', params


def _locations_id_range(db_alias, locations):
    """
    Lowest and highest region ID found inside any of locations, or None if they
    hold no regions at all.

    Region IDs were handed out chromosome by chromosome, so this is a narrow
    band.  Nothing relies on that for correctness: the band only ever serves as
    an extra bound alongside the real coordinate filter.
    """
    condition, params = _locations_condition(locations)
    # OFFSET 0 keeps the planner from "optimising" min/max into a walk along the
    # primary key until it meets the first region of the chromosome -- six
    # seconds for chr3, against 0.2 s for reading the location index.
    low, high = _cached_query(
        db_alias,
        f'SELECT min("ID"), max("ID") FROM ('
        f'SELECT "ID" FROM "TFBS_position" WHERE {condition} OFFSET 0) ids', params)
    return None if low is None else (low, high)


def _unique_by_coordinates(rows):
    """Collapse regions sharing exact coordinates, keeping the first."""
    seen, unique = set(), []
    for row in rows:
        key = (row['seqnames'], row['start'], row['end'])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def _fetch_dicts(cursor):
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def joint_search(db_alias, tf_names=None, cell_line=None, tfbs_type='all',
                 locations=None, chromosome=None, request=None, no_pagination=False):
    """
    Run a search whose filters must all hold together; returns (rows, count).

    Used whenever a cell line is selected.  Without one the older TFBS_name path
    is equivalent and better optimised for very large TFs, so it stays in place.
    """
    id_range = None
    if locations:
        id_range = _locations_id_range(db_alias, locations)
        if id_range is None:
            return [], 0

    ids_sql, ids_params = joint_region_ids_sql(
        db_alias, tf_names, cell_line, tfbs_type, id_range=id_range)
    if ids_sql is None:
        return [], 0

    if not locations and not chromosome:
        # Nothing but the evidence filters: count and page the IDs themselves.
        total = _cached_count(
            db_alias, f'SELECT count(*) FROM ({ids_sql}) ids', ids_params)
        window = None if no_pagination else _page_window(request)
        return _regions_for_ids_sql(db_alias, ids_sql, ids_params, window), total

    where = ['p."ID" IN (' + ids_sql + ')']
    where_params = list(ids_params)

    if chromosome:
        where.append('p."seqnames" = %s')
        where_params.append(chromosome)

    if locations:
        condition, condition_params = _locations_condition(locations, 'p')
        where.append(condition)
        where_params += condition_params

    clause = ' AND '.join(where)

    total = _cached_count(
        db_alias, 'SELECT count(*) FROM "TFBS_position" p WHERE ' + clause, where_params)

    sql = ('SELECT p."ID", p."seqnames", p."start", p."end" '
           'FROM "TFBS_position" p WHERE ' + clause + ' ORDER BY p."ID"')
    params = list(where_params)
    if not no_pagination:
        sql += ' OFFSET %s LIMIT %s'
        params += list(_page_window(request))
    with connections[db_alias].cursor() as cursor:
        cursor.execute(sql, params)
        rows = _fetch_dicts(cursor)

    return rows, total


def index(request):
    # Both species are sent to the page so its Human/Mouse toggle can switch
    # without a round trip; together they are only a few KB.
    database_stats = {
        species: stats
        for species in ('human', 'mouse')
        if (stats := load_database_stats(species))
    }
    context = {
        'motif_info_url': '/motif-info/',
        'benchmark_url': '/benchmark-info/',
        'genome_browser_url': '/genome-browser/',
        'database_stats': database_stats,
        'database_overview': load_database_overview(),
        'example_files': EXAMPLE_FILES,
    }
    return render(request, 'pages/index.html', context)

def search_results(request):
    query = request.GET.get('query', '').strip()
    species = request.GET.get('species', 'human')
    cell_line = request.GET.get('cell_line', '')
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    # A TF search opens with a summary of that TF: motif, counts, where its
    # regions lie.  It describes the TF across the whole database, whatever
    # cell line or TFBS type the results below are narrowed to.
    summary = None
    if query and not is_genomic_location(query):
        db_alias = 'human' if species == 'human' else 'mouse'
        try:
            summary = tf_summary.summary_for(
                db_alias, query, _resolve_tf_ids(db_alias, [query]))
        except Exception as exc:          # the summary must never break a search
            print(f'[tf summary] {query!r}: {exc}')

    # Just prepare the context for the template,
    # actual data will be loaded via AJAX from the API
    context = {
        'query': query,
        'species': species,
        'cell_line': cell_line,
        'tfbs_type': tfbs_type,
        'tf_summary': summary,
        'columns': [
            {'name': 'Chromosome', 'key': 'seqnames'},
            {'name': 'Start', 'key': 'start'},
            {'name': 'End', 'key': 'end'},
        ]
    }
    return render(request, 'pages/search_results.html', context)

class TFBSViewSet(viewsets.ViewSet):
    def list(self, request):
        query = request.query_params.get('query', '')
        species = request.query_params.get('species', 'human')
        cell_line = request.query_params.get('cell_line', '') or None
        tfbs_type = request.query_params.get('tfbs_type', '') or 'all'
        draw = int(request.query_params.get('draw', 1))

        # Early return if no query provided
        if not query:
            return Response({
                'draw': draw,
                'recordsTotal': 0,
                'recordsFiltered': 0,
                'data': []
            })

        db_alias = 'human' if species == 'human' else 'mouse'

        try:
            # Determine search method and execute query
            if is_genomic_location(query):
                chrom, start, end = parse_genomic_location(query)
                results, total_count = search_by_location(db_alias, chrom, start, end, request, cell_line=cell_line)
            else:
                results, total_count = search_by_tf_name(db_alias, query, request, cell_line=cell_line, tfbs_type=tfbs_type)

            # Add action links to each result (if results aren't empty)
            for result in results:
                result['actions'] = f"/tfbs-details/{result['ID']}/?species={species}"

            # Format response for DataTables
            return Response({
                'draw': draw,
                'recordsTotal': total_count,
                'recordsFiltered': total_count,
                'data': results
            })

        except Exception as e:
            error_details = traceback.format_exc()
            print(f"Error in TFBSViewSet: {str(e)}")
            print(f"Traceback: {error_details}")

            return Response({
                'draw': draw,
                'recordsTotal': 0,
                'recordsFiltered': 0,
                'data': [],
                'error': str(e),
                'details': error_details if settings.DEBUG else "See server logs for details"
            }, status=status.HTTP_200_OK)  # Return 200 so DataTables can display the error

# ---------------------------------------------------------------------------
# Region ID queries
#
# Searches and CSV downloads both start from a query returning the IDs of the
# matching regions; these build it.  The downloads themselves are produced by
# home/downloads.py.
# ---------------------------------------------------------------------------

# "UNKNOWN" stands in for regions whose TF was never assigned; it is not a
# transcription factor, so it is left out of the TF list download.
PLACEHOLDER_TF_NAMES = {'UNKNOWN'}

# Above this many names a batch falls back to one IN (...) list per column.
# Below it each name gets its own UNION branch, which is what keeps the result
# in ID order without a sort (see _tf_name_ids_sql).
TF_NAME_BRANCH_LIMIT = 50


TFBS_NAME_ID = '"TFBS_name"."ID"'


def _tf_name_ids_sql(tf_names, tfbs_type):
    """
    Build a query selecting the distinct "TFBS_position" IDs bound by any of
    tf_names, plus its parameters.

    Each UNION branch filters one "TFBS_name" column on one name, so it is
    served by that column's ("column", "ID") index as an index-only scan whose
    output is already in ID order.  The branches then merge without a sort,
    which lets "ORDER BY ID LIMIT 25" stop after reading a few dozen index
    entries however many regions the TF has.

    A combined '"TFBS" = %s OR "predicted_TFBS" = %s' filter can use neither
    index: Postgres walks the 226M row table in ID order discarding rows until
    it has found a page of matches, or scans the whole of it.  That was the
    search page's 10-20 second waits.
    See instruction/sql_index_for_downloads.sql for the indexes.
    """
    columns = []
    if tfbs_type != 'predicted':
        columns.append('TFBS')
    if tfbs_type != 'chip':
        columns.append('predicted_TFBS')

    branches, params = [], []
    if len(tf_names) <= TF_NAME_BRANCH_LIMIT:
        for column in columns:
            for name in tf_names:
                branches.append(f'SELECT "ID" FROM "TFBS_name" WHERE "{column}" = %s '
                                f'AND {_not_duplicate(TFBS_NAME_ID)}')
                params.append(name)
    else:
        placeholders = ','.join(['%s'] * len(tf_names))
        for column in columns:
            branches.append(
                f'SELECT "ID" FROM "TFBS_name" WHERE "{column}" IN ({placeholders}) '
                f'AND {_not_duplicate(TFBS_NAME_ID)}')
            params += list(tf_names)

    if len(branches) == 1:
        # Nothing to UNION with, so remove repeats of a region explicitly: it
        # has one "TFBS_name" row per TF it carries in the other column.
        return branches[0].replace('SELECT "ID"', 'SELECT DISTINCT "ID"', 1), params
    # UNION, not UNION ALL: a region matched by several branches is emitted once.
    return '\nUNION\n'.join(branches), params


POSITION_ID = '"TFBS_position"."ID"'


def _locations_ids_sql(locations):
    """
    Build a query selecting the "TFBS_position" IDs inside any of locations, a
    list of (chromosome, start, end) tuples.  A None start or end means "the
    whole chromosome".
    """
    condition, params = _locations_condition(locations)
    return (f'SELECT "ID" FROM "TFBS_position" WHERE {condition} '
            f'AND {_not_duplicate(POSITION_ID)}'), params


def _joint_ids_in_locations_sql(db_alias, locations, cell_line, tfbs_type):
    """
    Region IDs inside any of locations that also satisfy the cell line and
    assay filters, as a query plus parameters.
    """
    id_range = _locations_id_range(db_alias, locations)
    if id_range is None:
        return NO_REGION_IDS_SQL, []
    ids_sql, ids_params = joint_region_ids_sql(
        db_alias, None, cell_line, tfbs_type, id_range=id_range)
    condition, condition_params = _locations_condition(locations, 'q')
    sql = ('SELECT q."ID" FROM "TFBS_position" q WHERE q."ID" IN (' + ids_sql + ') '
           'AND ' + condition)
    return sql, list(ids_params) + condition_params


def _regions_for_ids_sql(db_alias, ids_sql, ids_params, window=None):
    """
    Rows of the results table for the regions ids_sql selects, in ID order.

    window is (offset, limit), or None for everything.  The IDs are paged first
    and only that page is looked up in "TFBS_position", so the cost of a page
    does not depend on how many regions match.
    """
    sql = f'SELECT "ID" FROM ({ids_sql}) src ORDER BY "ID"'
    params = list(ids_params)
    if window is not None:
        sql += ' OFFSET %s LIMIT %s'
        params += list(window)
    with connections[db_alias].cursor() as cursor:
        cursor.execute(sql, params)
        ids = [row[0] for row in cursor.fetchall()]
        if not ids:
            return []
        cursor.execute("""
            SELECT "ID", "seqnames", "start", "end"
            FROM "TFBS_position"
            WHERE "ID" = ANY(%s)
            ORDER BY "ID"
        """, [ids])
        return _unique_by_coordinates(_fetch_dicts(cursor))


def download_results(request):
    query = request.GET.get('query', '')
    species = request.GET.get('species', 'human')
    chromosome = request.GET.get('chromosome', '')
    cell_line = request.GET.get('cell_line', '') or None
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    db_alias = 'human' if species == 'human' else 'mouse'

    if (is_genomic_location(query)
            and parse_genomic_location(query)[0] not in _known_chromosomes(db_alias)):
        ids_sql, ids_params = NO_REGION_IDS_SQL, []
    elif cell_line:
        # Cell line selected: the TF, the cell line and the assay all have to
        # hold on the same evidence row, which only tf_evidence can express.
        if is_genomic_location(query):
            ids_sql, ids_params = _joint_ids_in_locations_sql(
                db_alias, [parse_genomic_location(query)], cell_line, tfbs_type)
        else:
            ids_sql, ids_params = joint_region_ids_sql(
                db_alias, [query], cell_line, tfbs_type)
    elif is_genomic_location(query):
        ids_sql, ids_params = _locations_ids_sql([parse_genomic_location(query)])
    else:
        ids_sql, ids_params = _tf_name_ids_sql([query], tfbs_type)

    return serve_region_csv(
        request, db_alias, ids_sql, ids_params, 'search_results.csv',
        chromosome=chromosome,
    )

def gather_tfbs_names(pk, species='human'):
    """
    Fetch TFBS and predicted_TFBS for a given TFBS region (by pk) from the TFBS_name table.
    Returns a dictionary with comma-separated strings of TFBS and predicted_TFBS values.
    """
    db_alias = 'human' if species == 'human' else 'mouse'
    from django.db import connections
    with connections[db_alias].cursor() as cursor:
        cursor.execute('''
            SELECT "TFBS", "predicted_TFBS"
            FROM "TFBS_name"
            WHERE "ID" = %s
        ''', [pk])
        rows = cursor.fetchall()
        
        # Initialize lists to store non-None values
        tfbs_values = []
        predicted_tfbs_values = []
        
        # Process each row
        for row in rows:
            tfbs, predicted_tfbs = row
            if tfbs is not None:
                tfbs_values.append(tfbs)
            if predicted_tfbs is not None:
                predicted_tfbs_values.append(predicted_tfbs)
        
        # Convert lists to comma-separated strings, or None if empty
        return {
            'tfbs': ', '.join(tfbs_values) if tfbs_values else None,
            'predicted_tfbs': ', '.join(predicted_tfbs_values) if predicted_tfbs_values else None
        }

def gather_source_info(pk, species='human'):
    """
    Fetch cell/tissue information for a given TFBS region (by pk) from the TFBS_source table.
    Returns a dictionary with cell/tissue information from the single cell_tissue column.
    """
    db_alias = 'human' if species == 'human' else 'mouse'
    from django.db import connections
    with connections[db_alias].cursor() as cursor:
        cursor.execute('''
            SELECT "cell_tissue"
        FROM "TFBS_cell_or_tissue"
            WHERE "ID" = %s
        ''', [pk])
        rows = cursor.fetchall()
        
        # Initialize set to store unique values
        cell_tissue_values = set()
        
        # Process each row
        for row in rows:
            cell_tissue = row[0]
            if cell_tissue is not None:
                cell_tissue_values.add(cell_tissue)
        
        # Join all unique values with commas
        return {
            'cell_tissue_info': ', '.join(sorted(cell_tissue_values)) if cell_tissue_values else None
        }

def gather_scores(pk, species='human'):
    """
    Fetch confident and important scores for a given TFBS region (by pk) from their respective tables.
    Returns a dictionary with both scores.
    """
    db_alias = 'human' if species == 'human' else 'mouse'
    from django.db import connections
    with connections[db_alias].cursor() as cursor:
        # Get confident score
        cursor.execute('''
            SELECT "confident_score"
            FROM "tfbs_confident_score"
            WHERE "id" = %s
        ''', [pk])
        confident_score = cursor.fetchall()
        
        # Get important score
        cursor.execute('''
            SELECT "importance_score"
            FROM "tfbs_importance_score"
            WHERE "id" = %s
        ''', [pk])
        important_score = cursor.fetchall()
        return {
            'confident_score': confident_score if confident_score and confident_score[0] is not None else None,
            'important_score': important_score if important_score and important_score[0] is not None else None
        }

def get_overlap_annotations(tfbs_id, species='human'):
    """
    Fetch all overlap annotation information for a given TFBS region (by pk) from various annotation tables.
    Returns a list of dictionaries containing annotation information.
    """
    db_alias = 'human' if species == 'human' else 'mouse'
    from django.db import connections
    overlap_annotations = []
    with connections[db_alias].cursor() as cursor:
        # 1. Get Enhancer information
        cursor.execute('''
            SELECT e."seqnames", e."start", e."end"
            FROM "TFBS_to_enhancer" te
            JOIN "Enhancer_GB" e ON te."enhancer_ID" = e."enhancer_ID"
            WHERE te."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Enhancer',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })

        # 2. Get Promoter information
        cursor.execute('''
            SELECT p."seqnames", p."start", p."end"
            FROM "TFBS_to_promoter" tp
            JOIN "Promoter" p ON tp."promoter_ID" = p."promoter_ID"
            WHERE tp."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Promoter',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })

        # 3. Get Histone information
        cursor.execute('''
            SELECT h."seqnames", h."start", h."end", h."histone"
            FROM "TFBS_to_histone" th
            JOIN "histone" h ON th."histone_ID" = h."histone_ID"
            WHERE th."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Histone',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': row[3] if row[3] else ''
            })

        # 4. Get cCREs information
        cursor.execute('''
            SELECT c."seqnames", c."start", c."end"
            FROM "TFBS_to_cCREs" tc
            JOIN "cCREs" c ON tc."cCREs_ID" = c."cCREs_ID"
            WHERE tc."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'cCREs',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })

        # 5. Get rE2G information
        cursor.execute('''
            SELECT r."seqnames", r."start", r."end", r."gene"
            FROM "TFBS_to_rE2G" tr
            JOIN "rE2G" r ON tr."rE2G_ID" = r."rE2G_ID"
            WHERE tr."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'rE2G',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': row[3] if row[3] else ''
            })

        # 6. Get TE information
        cursor.execute('''
            SELECT t."seqnames", t."start", t."end"
            FROM "TFBS_to_TE" tt
            JOIN "TE" t ON tt."TE_ID" = t."TE_ID"
            WHERE tt."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'TE',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })

        # 7. Get GWAS information
        cursor.execute('''
            SELECT g."seqnames", g."start", g."end", g."rs_ID"
            FROM "TFBS_to_GWAS" tg
            JOIN "GWAS" g ON tg."GWAS_ID" = g."GWAS_ID"
            WHERE tg."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'GWAS',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': row[3] if row[3] else ''
            })

        # 8. Get eQTL information
        cursor.execute('''
            SELECT e."seqnames", e."start", e."end", e."tissue"
            FROM "TFBS_to_eQTL" te
            JOIN "eQTL" e ON te."eQTL_ID" = e."eQTL_ID"
            WHERE te."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            extra_info = []
            if row[3]: extra_info.append(f"tissue: {row[3]}")
            overlap_annotations.append({
                'type': 'eQTL',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ', '.join(extra_info)
            })

        # 9. Get Blacklist information
        cursor.execute('''
            SELECT b."seqnames", b."start", b."end"
            FROM "TFBS_to_blacklist" tb
            JOIN "blacklist" b ON tb."blacklist_ID" = b."blacklist_ID"
            WHERE tb."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Blacklist',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })

        # 10. Get Cookbook_ChIP information
        cursor.execute('''
            SELECT c."seqnames", c."start", c."end", c."TF_name"
            FROM "TFBS_to_Cookbook_ChIP" tc
            JOIN "Cookbook_ChIP" c ON tc."Cookbook_ChIP_ID" = c."Cookbook_ChIP_ID"
            WHERE tc."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Cookbook_ChIP',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': row[3] if row[3] else ''
            })

        # 11. Get Cookbook_GHT_SELEX information
        cursor.execute('''
            SELECT c."seqnames", c."start", c."end", c."TF_name"
            FROM "TFBS_to_Cookbook_GHT_SELEX" tc
            JOIN "Cookbook_GHT_SELEX" c ON tc."Cookbook_GHT_SELEX_ID" = c."Cookbook_GHT_SELEX_ID"
            WHERE tc."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'Cookbook_GHT_SELEX',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': row[3] if row[3] else ''
            })

        # 12. Get variable_CpG information
        cursor.execute('''
            SELECT v."seqnames", v."start", v."end"
            FROM "TFBS_to_variable_CpG" tv
            JOIN "variable_CpG" v ON tv."variable_CpG_ID" = v."variable_CpG_ID"
            WHERE tv."ID" = %s
        ''', [tfbs_id])
        for row in cursor.fetchall():
            overlap_annotations.append({
                'type': 'variable_CpG',
                'chr': row[0],
                'start': row[1],
                'end': row[2],
                'extra': ''
            })
    return overlap_annotations

# Rows the "Specific TF table" shows before truncating.  A handful of regions
# carry hundreds of distinct binding sites and rendering them all makes the
# detail page unusable; the count above the table always reports the true total.
SPECIFIC_TF_LIMIT = 500


def _specific_tf_sites(pk, species='human'):
    """
    Every distinct (TF, site) pair recorded inside one TFBS region.

    The region is a merged interval; tf_evidence records the individual site
    each TF was seen at, as offsets from the region start.  A site may extend a
    little beyond the region on either side, which is expected for a consensus
    interval, so the coordinates are reported as they fall rather than clamped.

    The same site is usually recorded once per biological sample, so those are
    collapsed into a sample count.  Shared by the detail page and its download,
    which is why it returns everything and leaves truncation to the caller.
    """
    db_alias = 'human' if species == 'human' else 'mouse'

    with connections[db_alias].cursor() as cursor:
        # tf_evidence is partitioned by region_id, so filtering on it lets
        # Postgres read only the one chromosome's partition.
        cursor.execute("""
            SELECT d."tf_symbol",
                   p."seqnames",
                   p."start" + e."site_start_off" AS site_start,
                   p."start" + e."site_end_off"   AS site_end,
                   bool_or(e."evidence" = 'b')    AS measured,
                   count(DISTINCT e."cell_id")    AS samples
            FROM "tf_evidence" e
            JOIN "TFBS_position" p ON p."ID" = e."region_id"
            JOIN "tf_dictionary" d ON d."tf_id" = e."tf_id"
            WHERE e."region_id" = %s
            GROUP BY 1, 2, 3, 4
            ORDER BY site_start, d."tf_symbol"
        """, [pk])
        rows = cursor.fetchall()

    return [{
        'tf': tf,
        'chr': seqnames,
        'start': start,
        'end': end,
        # 'b' is a measured ChIP-seq site, 'p' a motif predicted in open
        # chromatin -- the same split the search filter offers.
        'evidence': 'ChIP-seq' if measured else 'Predicted',
        'samples': samples,
    } for tf, seqnames, start, end, measured, samples in rows]


def gather_specific_tf_sites(pk, species='human'):
    """Detail-page view of _specific_tf_sites, truncated for rendering."""
    sites = _specific_tf_sites(pk, species)
    return {
        'specific_tf_sites': sites[:SPECIFIC_TF_LIMIT],
        'specific_tf_total': len(sites),
        'specific_tf_truncated': len(sites) > SPECIFIC_TF_LIMIT,
    }


def download_specific_tf_sites(request, pk):
    """
    Download the Specific TF table for one region as CSV.

    Returns every site, not the first SPECIFIC_TF_LIMIT the page renders -- a
    download that silently stopped where the table does would be worse than no
    download at all.  At most ~1,000 rows, so no streaming needed here.
    """
    species = 'mouse' if request.GET.get('species') == 'mouse' else 'human'
    sites = _specific_tf_sites(pk, species)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = (
        f'attachment; filename="specific_tf_sites_{species}_region_{pk}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(['Chr', 'Start', 'End', 'TF', 'Evidence', 'Samples'])
    for site in sites:
        writer.writerow([site['chr'], site['start'], site['end'],
                         site['tf'], site['evidence'], site['samples']])
    return response


# Reference assembly each species' coordinates are on.  Determined by comparing
# the data's own per-chromosome maxima against the published chromosome lengths:
# human carries tens of thousands of positions that only fit hg38 (chr20 beyond
# the hg19 end, chr5, chr7, chr11, chr3), and mouse sits entirely inside mm10
# while overrunning mm39.  Getting this wrong would silently misplace every
# feature against the genes and sequence igv.js draws beneath them.
GENOME_BUILD = {'human': 'hg38', 'mouse': 'mm10'}

# Flat, readable colours per track; the region itself is the one that stands out.
TRACK_COLOURS = {
    'region': '#d64545',
    'sites': '#2a78d6',
    'annotation': '#1baf7a',
}


def build_genome_tracks(region, sites, annotations, species):
    """
    Assemble the igv.js track list for one region's detail page.

    Features are handed to igv.js inline rather than served as BED: the page has
    already queried all of it for the tables above, so a second round trip would
    only duplicate the work.

    Returns None when the region has no coordinates, so the template can leave
    the browser out rather than render an empty one.
    """
    if not region.get('chr') or region.get('start') is None:
        return None

    chrom, start, end = region['chr'], region['start'], region['end']

    tracks = [{
        'name': 'TFBS region',
        'color': TRACK_COLOURS['region'],
        'features': [{
            'chr': chrom, 'start': start, 'end': end,
            'name': f'{chrom}:{start}-{end}',
        }],
    }]

    if sites:
        tracks.append({
            'name': 'Specific TF sites',
            'color': TRACK_COLOURS['sites'],
            'features': [{
                'chr': site['chr'], 'start': site['start'], 'end': site['end'],
                'name': f"{site['tf']} ({site['evidence']})",
            } for site in sites],
        })

    # One track per annotation type, so a reader can tell an enhancer from a
    # histone peak without opening a popup.  Types with nothing to show are
    # left out entirely.
    by_type = {}
    for annotation in annotations or []:
        if not annotation.get('chr') or annotation.get('start') is None:
            continue
        by_type.setdefault(annotation['type'], []).append({
            'chr': annotation['chr'],
            'start': annotation['start'],
            'end': annotation['end'],
            'name': annotation.get('extra') or annotation['type'],
        })
    for annotation_type, features in sorted(by_type.items()):
        label = {'Cookbook_ChIP': 'Codebook ChIP',
                 'Cookbook_GHT_SELEX': 'Codebook GHT-SELEX'}.get(annotation_type, annotation_type)
        tracks.append({
            'name': label,
            'color': TRACK_COLOURS['annotation'],
            'features': features,
        })

    # Pad the initial view so the region is not flush against the edges, and
    # keep a floor so a 10 bp region does not open zoomed past the base level.
    span = max(end - start, 1)
    padding = max(span, 200)
    return {
        'genome': GENOME_BUILD.get(species, 'hg38'),
        'locus': f'{chrom}:{max(start - padding, 1)}-{end + padding}',
        'tracks': tracks,
    }


def tfbs_details(request, pk):
    species = request.GET.get('species', 'human')
    region_info = gather_information_chr_start_end(pk, species)
    tfbs_info = gather_tfbs_names(pk, species)
    source_info = gather_source_info(pk, species)
    scores_info = gather_scores(pk, species)
    overlap_annotations = get_overlap_annotations(pk, species)
    specific_tf_info = gather_specific_tf_sites(pk, species)
    genome_tracks = build_genome_tracks(
        region_info, specific_tf_info['specific_tf_sites'], overlap_annotations, species)
    
    # Get proportion information
    proportion_info = get_proportion_info(
        tfbs_info.get('tfbs'), 
        tfbs_info.get('predicted_tfbs'), 
        source_info.get('cell_tissue_info'), 
        species
    )
    
    context = {
        **region_info, 
        **tfbs_info, 
        **source_info, 
        **scores_info, 
        **specific_tf_info,
        # Needed to build the Specific TF table's download link.
        'pk': pk,
        'species': species,
        'genome_tracks': genome_tracks,
        'overlap_annotations': overlap_annotations,
        'proportion_info': proportion_info
    }
    return render(request, 'pages/tfbs_details.html', context)

def gather_information_chr_start_end(pk, species='human'):
    """
    Fetch Chr, Start, and End for a given TFBS region (by pk) from the TFBS_position table.
    Returns a dictionary: {'chr': ..., 'start': ..., 'end': ...}
    """
    db_alias = 'human' if species == 'human' else 'mouse'
    from django.db import connections
    with connections[db_alias].cursor() as cursor:
        cursor.execute('''
            SELECT "seqnames", "start", "end"
            FROM "TFBS_position"
            WHERE "ID" = %s
        ''', [pk])
        row = cursor.fetchone()
        if row:
            return {'chr': row[0], 'start': row[1], 'end': row[2]}
        else:
            return {'chr': None, 'start': None, 'end': None}

# Helper functions
# chr1 ... chr22, chrX, chrY, chrM, alone or followed by ",start,end".
GENOMIC_LOCATION_RE = re.compile(r'^chr(\d+|[XYM])(,\d+,\d+)?$', re.IGNORECASE)


def is_genomic_location(query):
    return bool(GENOMIC_LOCATION_RE.match(query.strip()))


def _chromosome_name(name):
    """'CHRx' -> 'chrX': the spelling the database uses."""
    return 'chr' + name.strip()[3:].upper()


def parse_genomic_location(query):
    query = query.strip()
    if ',' in query:
        parts = query.split(',')
        return _chromosome_name(parts[0]), int(parts[1]), int(parts[2])
    # For chromosome-only queries
    return _chromosome_name(query), None, None


def _known_chromosomes(db_alias):
    """
    Chromosomes the database has regions on.  "seqnames" is an enum, and
    comparing it with a name outside the enum (chr23, or chrY in a database
    without it) is an SQL error rather than an empty answer -- so locations are
    checked against this first.
    """
    return set(_cached_query(
        db_alias,
        'SELECT array_agg(v::text) FROM unnest(enum_range(NULL::chromosome)) v', [])[0])


def _known_locations(db_alias, locations):
    known = _known_chromosomes(db_alias)
    return [location for location in locations if location[0] in known]

def _location_rows(db_alias, chromosome, start, end, window=None):
    """
    Regions inside one interval (or on one chromosome), in genomic order.

    Ordered exactly as the ("seqnames", "start", "end", "ID") index is, so a
    page is read straight off the index with no sort.
    See instruction/sql_index_for_search.sql.
    """
    condition, params = _location_condition(chromosome, start, end)
    sql = (f'SELECT "ID", "seqnames", "start", "end" FROM "TFBS_position" '
           f'WHERE {condition} AND {_not_duplicate(POSITION_ID)} '
           f'ORDER BY "start", "end", "ID"')
    if window is not None:
        sql += ' OFFSET %s LIMIT %s'
        params = params + list(window)
    with connections[db_alias].cursor() as cursor:
        cursor.execute(sql, params)
        return _fetch_dicts(cursor)


def _location_count(db_alias, chromosome, start, end):
    condition, params = _location_condition(chromosome, start, end)
    return _cached_count(
        db_alias, f'SELECT COUNT(*) FROM "TFBS_position" WHERE {condition} '
                  f'AND {_not_duplicate(POSITION_ID)}', params)


def _tf_name_count(db_alias, tf_names, tfbs_type):
    """Regions per TF from the pre-computed tfbs_name_counts, summed."""
    column = {'chip': 'tfbs_count', 'predicted': 'predicted_tfbs_count'}.get(
        tfbs_type, 'all_count')
    placeholders = ','.join(['%s'] * len(tf_names))
    total = _cached_count(
        db_alias,
        f'SELECT COALESCE(SUM({column}), 0) FROM tfbs_name_counts '
        f'WHERE tfbs IN ({placeholders})',
        list(tf_names))

    # tfbs_name_counts counts every copy of a duplicated region; take the extra
    # copies off again, TF by TF, so the total matches the rows listed.
    name_columns = {'chip': ['TFBS'], 'predicted': ['predicted_TFBS']}.get(
        tfbs_type, ['TFBS', 'predicted_TFBS'])
    for name in tf_names:
        matches = ' OR '.join(
            f'EXISTS (SELECT 1 FROM "TFBS_name" n WHERE n."{name_column}" = %s '
            f'AND n."ID" = dup."ID")' for name_column in name_columns)
        total -= _cached_count(
            db_alias,
            f'SELECT count(*) FROM "tfbs_duplicate_region" dup WHERE {matches}',
            [name] * len(name_columns))
    return max(total, 0)


def search_by_location(db_alias, chromosome, start, end, request, no_pagination=False, cell_line=None):
    if chromosome not in _known_chromosomes(db_alias):
        return [], 0

    if cell_line:
        return joint_search(db_alias, cell_line=cell_line,
                            locations=[(chromosome, start, end)],
                            request=request, no_pagination=no_pagination)

    try:
        window = None if no_pagination else _page_window(request)
        count = _location_count(db_alias, chromosome, start, end)
        rows = _location_rows(db_alias, chromosome, start, end, window)
        return _unique_by_coordinates(rows), count
    except Exception as e:
        print(f"Database error in search_by_location: {str(e)}")
        raise

def search_by_tf_name(db_alias, tf_name, request, no_pagination=False, cell_line=None, tfbs_type='all'):
    # With a cell line selected the filters have to hold together, which only
    # tf_evidence can express.  Without one this function's own path is
    # equivalent and faster, so it is kept.
    if cell_line:
        return joint_search(db_alias, tf_names=[tf_name], cell_line=cell_line,
                            tfbs_type=tfbs_type, request=request,
                            no_pagination=no_pagination)

    try:
        window = None if no_pagination else _page_window(request)
        count = _tf_name_count(db_alias, [tf_name], tfbs_type)
        ids_sql, ids_params = _tf_name_ids_sql([tf_name], tfbs_type)
        return _regions_for_ids_sql(db_alias, ids_sql, ids_params, window), count
    except Exception as e:
        print(f"Database error in search_by_tf_name: {str(e)}")
        raise

def batch_search_by_tf_name(db_alias, tf_names, request=None, no_pagination=False, cell_line=None, tfbs_type='all'):
    """
    Batch search for multiple TF names using the same pattern as search_by_tf_name.
    """
    if not tf_names:
        return [], 0

    if cell_line:
        return joint_search(db_alias, tf_names=tf_names, cell_line=cell_line,
                            tfbs_type=tfbs_type, request=request,
                            no_pagination=no_pagination)

    try:
        window = None if no_pagination else _page_window(request)
        # Summed per TF, so a region bound by two of the names counts twice.
        count = _tf_name_count(db_alias, tf_names, tfbs_type)
        ids_sql, ids_params = _tf_name_ids_sql(tf_names, tfbs_type)
        return _regions_for_ids_sql(db_alias, ids_sql, ids_params, window), count
    except Exception as e:
        print(f"Database error in batch_search_by_tf_name: {str(e)}")
        raise

def batch_search_by_location(db_alias, locations, request=None, no_pagination=False, cell_line=None):
    """
    Batch search for multiple genomic locations using the same pattern as search_by_location.
    locations: list of tuples [(chromosome, start, end), ...]
    """
    locations = _known_locations(db_alias, locations)
    if not locations:
        return [], 0

    if cell_line:
        return joint_search(db_alias, cell_line=cell_line, locations=locations,
                            request=request, no_pagination=no_pagination)

    try:
        window = None if no_pagination else _page_window(request)
        total_count = 0
        all_results = []
        # Each location is counted and paged on its own, as before.
        for chromosome, start, end in locations:
            total_count += _location_count(db_alias, chromosome, start, end)
            all_results.extend(_location_rows(db_alias, chromosome, start, end, window))
        return _unique_by_coordinates(all_results), total_count
    except Exception as e:
        print(f"Database error in batch_search_by_location: {str(e)}")
        raise

def _about_breakdown(key):
    """
    Rows of an About page table: one per source database or assay, with the
    number of regions it contributes in each species ('' where it has none).
    Ordered by the human figure, then the mouse one.
    """
    per_species = {}
    for species in ('human', 'mouse'):
        stats = load_database_stats(species)
        per_species[species] = (
            {item['label']: item['value'] for item in stats[key]} if stats else {})

    labels = set(per_species['human']) | set(per_species['mouse'])
    rows = [{
        'label': label,
        'human': per_species['human'].get(label),
        'mouse': per_species['mouse'].get(label),
    } for label in labels]
    rows.sort(key=lambda row: (-(row['human'] or 0), -(row['mouse'] or 0)))
    for row in rows:
        for species in ('human', 'mouse'):
            row[species] = f"{row[species]:,}" if row[species] else ''
    return rows


def about(request):
    """
    View function for the About page.
    """
    # Reuses the home page's pre-computed figures so the prose cannot drift
    # from what is actually loaded.
    summary = []
    for species in ('human', 'mouse'):
        stats = load_database_stats(species)
        if not stats:
            continue
        totals = stats['totals']
        summary.append({
            'species': species.title(),
            'regions': f"{totals['regions']:,}",
            'tfs': f"{totals['tfs']:,}",
            'cell_tissues': f"{totals['cell_tissues']:,}",
            'sources': totals['sources'],
            'assays': totals['assays'],
            'sources_list': ', '.join(s['label'] for s in stats['by_source']),
            'assays_list': ', '.join(s['label'] for s in stats['by_assay']),
        })

    return render(request, 'pages/about.html', {
        'summary': summary,
        'source_rows': _about_breakdown('by_source'),
        'assay_rows': _about_breakdown('by_assay'),
    })


def download_tf_list(request):
    """
    Download the list of transcription factors for one species as CSV.

    Small enough (a couple of thousand rows) to build in one response, unlike
    the region downloads.
    """
    species = 'mouse' if request.GET.get('species') == 'mouse' else 'human'
    db_alias = species

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = (
        f'attachment; filename="tfbspedia_transcription_factors_{species}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(['TF', 'Regions_total', 'Regions_ChIP_seq', 'Regions_predicted'])

    with connections[db_alias].cursor() as cursor:
        cursor.execute("""
            SELECT "tfbs", "all_count", "tfbs_count", "predicted_tfbs_count"
            FROM "tfbs_name_counts"
            WHERE "tfbs" <> ALL(%s)
            ORDER BY "tfbs"
        """, [sorted(PLACEHOLDER_TF_NAMES)])
        for name, total, chip, predicted in cursor.fetchall():
            writer.writerow([
                name,
                '' if total is None else total,
                '' if chip is None else chip,
                '' if predicted is None else predicted,
            ])

    return response

def evaluation_metrics(request):
    """
    View function for the evaluation metrics explanation page.
    """
    return render(request, 'pages/evaluation_metrics.html')

def batch_search(request):
    """
    Handle file upload and batch search for multiple TF names and regions.
    """
    if request.method == 'POST':
        if 'search_file' not in request.FILES:
            messages.error(request, 'No file uploaded. Please select a file.')
            return redirect('index')
        
        file = request.FILES['search_file']
        species = request.POST.get('species', 'human')
        cell_line = request.POST.get('cell_line', '')
        tfbs_type = request.POST.get('tfbs_type', '') or 'all'

        if file.size > 10 * 1024 * 1024:  # 10MB limit
            messages.error(request, 'File size too large. Please keep files under 10MB.')
            return redirect('index')
        
        try:
            # Read file content
            file_content = file.read().decode('utf-8')
            queries = parse_batch_file(file_content)
            
            if not queries:
                messages.error(request, 'No valid search terms found in the file.')
                return redirect('index')
            
            if len(queries) > 1000:  # Limit number of queries
                messages.error(request, 'Too many search terms. Please limit to 1000 queries per file.')
                return redirect('index')
            
            # Store file content in session for batch processing
            request.session['batch_file_content'] = file_content
            
            # Process batch search and redirect to results
            redirect_url = f"{reverse('batch_results')}?species={species}&query_count={len(queries)}"
            from urllib.parse import quote
            if cell_line:
                redirect_url += f"&cell_line={quote(cell_line)}"
            if tfbs_type and tfbs_type != 'all':
                redirect_url += f"&tfbs_type={quote(tfbs_type)}"
            return redirect(redirect_url)
            
        except Exception as e:
            messages.error(request, f'Error processing file: {str(e)}')
            return redirect('index')
    
    return redirect('index')

def batch_results(request):
    """
    Display batch search results page.
    """
    species = request.GET.get('species', 'human')
    query_count = request.GET.get('query_count', 0)
    cell_line = request.GET.get('cell_line', '')
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    context = {
        'species': species,
        'query_count': query_count,
        'cell_line': cell_line,
        'tfbs_type': tfbs_type,
        'is_batch_search': True,
        'columns': [
            {'name': 'Chromosome', 'key': 'seqnames'},
            {'name': 'Start', 'key': 'start'},
            {'name': 'End', 'key': 'end'},
        ]
    }
    return render(request, 'pages/batch_results.html', context)

class BatchTFBSViewSet(viewsets.ViewSet):
    """
    API endpoint for batch search processing.
    """
    def list(self, request):
        file_content = request.session.get('batch_file_content', '')
        species = request.query_params.get('species', 'human')
        cell_line = request.query_params.get('cell_line', '') or None
        tfbs_type = request.query_params.get('tfbs_type', '') or 'all'
        draw = int(request.query_params.get('draw', 1))

        # Early return if no file content provided
        if not file_content:
            return Response({
                'draw': draw,
                'recordsTotal': 0,
                'recordsFiltered': 0,
                'data': []
            })

        db_alias = 'human' if species == 'human' else 'mouse'

        try:
            # Parse queries and execute batch search
            queries = parse_batch_file(file_content)

            # Separate TF names and genomic locations
            tf_names = []
            locations = []

            for query in queries:
                if is_genomic_location(query):
                    chrom, start, end = parse_genomic_location(query)
                    locations.append((chrom, start, end))
                else:
                    tf_names.append(query)

            # Execute batch searches (paginated)
            all_results = []
            total_count = 0

            # Process TF names in batch
            if tf_names:
                tf_results, tf_total_count = batch_search_by_tf_name(db_alias, tf_names, request, no_pagination=False, cell_line=cell_line, tfbs_type=tfbs_type)
                total_count += tf_total_count
                for result in tf_results:
                    result['actions'] = f"/tfbs-details/{result['ID']}/?species={species}"
                    all_results.append(result)

            # Process genomic locations in batch
            if locations:
                location_results, location_total_count = batch_search_by_location(db_alias, locations, request, no_pagination=False, cell_line=cell_line)
                total_count += location_total_count
                for result in location_results:
                    result['actions'] = f"/tfbs-details/{result['ID']}/?species={species}"
                    all_results.append(result)
            
            # Format response for DataTables
            return Response({
                'draw': draw,
                'recordsTotal': total_count,
                'recordsFiltered': total_count,
                'data': all_results
            })
            
        except Exception as e:
            error_details = traceback.format_exc()
            print(f"Error in BatchTFBSViewSet: {str(e)}")
            print(f"Traceback: {error_details}")
            
            return Response({
                'draw': draw,
                'recordsTotal': 0,
                'recordsFiltered': 0,
                'data': [],
                'error': str(e),
                'details': error_details if settings.DEBUG else "See server logs for details"
            }, status=status.HTTP_200_OK)  # Return 200 so DataTables can display the error

# Lines a BED file may carry that are not intervals.
BED_SKIP_PREFIXES = ('#', 'track', 'browser')
BED_HEADER_WORDS = {'chrom', 'chr', 'chromosome', 'seqnames', 'seqname'}


def _bed_location(fields):
    """
    'chr,start,end' for a BED line already split into fields, or None when the
    line is not an interval.  Only the first three columns are read, so BED3 to
    BED12 (and narrowPeak / broadPeak) all work.
    """
    if len(fields) < 3 or not fields[1].isdigit() or not fields[2].isdigit():
        return None
    location = f'{fields[0]},{fields[1]},{fields[2]}'
    return location if is_genomic_location(location) else None


def parse_batch_file(file_content):
    """
    Search terms from an uploaded file, one per line:

      * a TF name                      CTCF
      * a region, the site's own form  chr1,10000,20000
      * a region as a BED line         chr1<TAB>10000<TAB>20000[<TAB>more columns]
      * a CSV / TSV row                its first column is used

    Blank lines, '#' comments and BED 'track' / 'browser' / header lines are
    skipped.
    """
    queries = []

    for line in file_content.replace('\ufeff', '').splitlines():
        line = line.strip().rstrip(',').strip()
        if not line or line.lower().startswith(BED_SKIP_PREFIXES):
            continue

        if is_genomic_location(line):
            queries.append(line)
            continue

        # BED: columns separated by tabs (or runs of spaces).
        fields = line.split('\t') if '\t' in line else line.split()
        fields = [field.strip() for field in fields]
        if len(fields) >= 3:
            if fields[0].lower() in BED_HEADER_WORDS:
                continue
            location = _bed_location(fields)
            if location:
                queries.append(location)
                continue
            if fields[1].isdigit() and fields[2].isdigit():
                continue      # an interval on a contig the site has no data for

        # CSV / TSV: the first column is the search term.
        first = re.split(r'[,\t]', line)[0].strip()
        if first:
            queries.append(first)

    return queries


# Example upload files offered on the home page: name -> (label, description).
# The files live in staticfiles/documents/examples/.
EXAMPLE_FILES = [
    {'name': 'example_tf_names.txt', 'label': 'TF names (.txt)',
     'note': '5 transcription factors, one per line'},
    {'name': 'example_regions.bed', 'label': 'Regions (.bed)',
     'note': '8 genomic intervals in BED format'},
    {'name': 'example_mixed.csv', 'label': 'TF names and regions (.csv)',
     'note': 'both kinds of search term in one file'},
]
EXAMPLE_DIR = os.path.join('staticfiles', 'documents', 'examples')


def download_example(request, name):
    """One of the example upload files, as a download."""
    if name not in {example['name'] for example in EXAMPLE_FILES}:
        return HttpResponse('No such example file', status=404)
    try:
        with open(os.path.join(EXAMPLE_DIR, name), 'rb') as f:
            content = f.read()
    except OSError:
        return HttpResponse('No such example file', status=404)
    response = HttpResponse(content, content_type='text/plain; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{name}"'
    return response


_database_overview_cache = {}


def load_database_overview():
    """
    The source x assay overview drawn at the top of the home page's "Database at
    a glance" (staticfiles/documents/database_overview.json).  Unlike the other
    statistics these are counts of experiments and annotation sets, which the
    database does not hold, so the file is maintained by hand.
    """
    if 'data' not in _database_overview_cache:
        path = os.path.join('staticfiles', 'documents', 'database_overview.json')
        data = None
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            print(f'[overview] could not read {path}: {exc}')
        _database_overview_cache['data'] = data
    return _database_overview_cache['data']


def download_batch_results(request):
    """
    Download batch search results as CSV.

    Streamed the same way as download_results: a batch of TF names easily adds
    up to several million regions, so the rows are never materialised.
    """
    file_content = request.session.get('batch_file_content', '')
    species = request.GET.get('species', 'human')
    cell_line = request.GET.get('cell_line', '') or None
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    if not file_content:
        return HttpResponse("No batch search data available", status=400)

    db_alias = 'human' if species == 'human' else 'mouse'

    try:
        queries = parse_batch_file(file_content)

        # Separate TF names and genomic locations
        tf_names = []
        locations = []
        for query in queries:
            if is_genomic_location(query):
                locations.append(parse_genomic_location(query))
            else:
                tf_names.append(query)
        locations = _known_locations(db_alias, locations)

        # One UNION-ed source so both kinds of query stream out of a single
        # ID-ordered scan, with regions matched twice emitted once.
        sources, source_params = [], []
        if tf_names:
            if cell_line:
                sql, params = joint_region_ids_sql(db_alias, tf_names, cell_line, tfbs_type)
            else:
                sql, params = _tf_name_ids_sql(tf_names, tfbs_type)
            sources.append(sql)
            source_params += params
        if locations:
            if cell_line:
                sql, params = _joint_ids_in_locations_sql(
                    db_alias, locations, cell_line, tfbs_type)
            else:
                sql, params = _locations_ids_sql(locations)
            sources.append(sql)
            source_params += params

        if not sources:
            return HttpResponse("No batch search data available", status=400)

        return serve_region_csv(
            request, db_alias, '\nUNION\n'.join(sources), source_params,
            'batch_search_results.csv',
        )

    except Exception as e:
        return HttpResponse(f"Error generating CSV: {str(e)}", status=500)

def get_all_tf_names(request):
    """
    Fetch all unique TF names from tfbs_name_counts table for autocomplete.
    """
    species = request.GET.get('species', 'human')
    query = request.GET.get('query', '').lower()
    
    db_alias = 'human' if species == 'human' else 'mouse'
    
    try:
        with connections[db_alias].cursor() as cursor:
            if query:
                # Search for TF names that contain the query
                cursor.execute('''
                    SELECT DISTINCT "tfbs"
                    FROM "tfbs_name_counts"
                    WHERE LOWER("tfbs") LIKE %s
                    ORDER BY "tfbs"
                    LIMIT 20
                ''', [f'%{query}%'])
            else:
                # Return first 20 TF names if no query
                cursor.execute('''
                    SELECT DISTINCT "tfbs"
                    FROM "tfbs_name_counts"
                    ORDER BY "tfbs"
                    LIMIT 20
                ''')
            
            tf_names = [row[0] for row in cursor.fetchall()]
            
            return JsonResponse({
                'success': True,
                'tf_names': tf_names
            })
            
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

# Placeholder cell labels, which name no actual sample.
PLACEHOLDER_CELL_LABELS = ('UNKNOWN', 'MULTIPLE')
UNKNOWN_CELL_LABEL = 'UNKNOWN'

# Module-level cache: species -> [cell label, ...]
_cell_tissue_cache = {}


def _searchable_cell_tissues(species):
    """Every cell line and tissue the cell-line filter can resolve, sorted."""
    if species not in _cell_tissue_cache:
        placeholders = ','.join(['%s'] * len(PLACEHOLDER_CELL_LABELS))
        with connections[species].cursor() as cursor:
            cursor.execute(f"""
                SELECT DISTINCT "cell_label"
                FROM "cell_dictionary"
                WHERE "cell_label" IS NOT NULL
                  AND "cell_label" NOT IN ({placeholders})
                ORDER BY "cell_label"
            """, list(PLACEHOLDER_CELL_LABELS))
            _cell_tissue_cache[species] = [row[0] for row in cursor.fetchall()]
    return _cell_tissue_cache[species]


def _cells_with_tf_data(species, tf_ids, tfbs_type):
    """
    Labels of the cell lines and tissues in which any of the TFs has data.
    Read from the pre-built tf_cells file; the database is only asked when that
    file is missing, which takes seconds rather than microseconds.
    """
    found = tf_summary.cells_for(species, tf_ids, tfbs_type)
    if found is not None:
        return found
    evidence = EVIDENCE_FOR_TFBS_TYPE.get(tfbs_type)
    evidence_sql = ' AND e."evidence" = %s' if evidence else ''
    return set(_cached_query(species, f"""
        SELECT COALESCE(array_agg(c."cell_label"), '{{}}') FROM "cell_dictionary" c
        WHERE EXISTS (SELECT 1 FROM "tf_evidence" e
                      WHERE e."cell_id" = c."cell_id" AND e."tf_id" = ANY(%s){evidence_sql})
    """, [list(tf_ids)] + ([evidence] if evidence else []))[0])


def get_all_cell_tissues(request):
    """
    The cell lines and tissues to offer in the cell-line menu.

    With no search term this is every one that can be searched.  Sourced from
    cell_dictionary rather than the legacy cell_tissue column, because the
    cell-line filter resolves names through that dictionary.

    With TF names -- `query` for one, or an uploaded `search_file` for several
    -- only the cell lines in which at least one of those TFs has data are
    returned (of the chosen `tfbs_type`, if any), so the menu never offers a
    choice that can only return nothing.  The full list comes back, with
    "filtered": false, when the terms include a genomic region (a region can
    lie in any cell line) or when no name is a known TF (someone still typing).
    """
    source = request.POST if request.method == 'POST' else request.GET
    species = 'mouse' if source.get('species') == 'mouse' else 'human'
    tfbs_type = source.get('tfbs_type', '') or 'all'
    everything = _searchable_cell_tissues(species)

    terms = []
    if source.get('query', '').strip():
        terms = [source['query'].strip()]
    elif request.method == 'POST' and 'search_file' in request.FILES:
        upload = request.FILES['search_file']
        if upload.size <= 10 * 1024 * 1024:
            try:
                terms = parse_batch_file(upload.read().decode('utf-8'))[:1000]
            except UnicodeDecodeError:
                terms = []

    # Sites whose source named no cell line sit under UNKNOWN.  The menu offers
    # that too, as "Unknown", whenever the terms have such sites.
    cells, filtered, tf_count, unknown = everything, False, 0, True
    if terms and not any(is_genomic_location(term) for term in terms):
        try:
            tf_ids = _resolve_tf_ids(species, terms)
            if tf_ids:
                available = _cells_with_tf_data(species, tf_ids, tfbs_type)
                cells = [label for label in everything if label in available]
                unknown = UNKNOWN_CELL_LABEL in available
                filtered, tf_count = True, len(terms)
        except Exception as exc:        # fall back to the full list
            print(f'[cell tissues] {exc}')

    return JsonResponse({
        'success': True,
        'cell_tissues': cells,
        'filtered': filtered,
        'unknown': UNKNOWN_CELL_LABEL if unknown else '',
        'total': len(everything),
        'tf_count': tf_count,
    })

# ---------------------------------------------------------------------------
# Public REST API (/api/v1/)
#
# A small, documented surface for programmatic access: query binding regions by
# genomic interval, transcription factor, cell line or tissue, and assay type.
#
# Filters are composed through joint_region_ids_sql, the same path the website
# search uses, so the API cannot drift back to matching a TF in one cell line
# against a region seen in another.
# ---------------------------------------------------------------------------

API_VERSION = 'v1'

# Mirrors UniBind's convention, which this API is modelled on.
API_DEFAULT_PAGE_SIZE = 100
API_MAX_PAGE_SIZE = 1000

API_SPECIES = ('human', 'mouse')
API_TFBS_TYPES = ('all', 'chip', 'predicted')

# chr1:10,000-20,000 and chr1,10000,20000 are both accepted.
API_REGION_RE = re.compile(
    r'^(?P<chr>chr[0-9XYM]+)[:,\s]+(?P<start>[\d,]+)[-,\s]+(?P<end>[\d,]+)$',
    re.IGNORECASE)


class ApiError(Exception):
    """A bad request, reported to the caller as JSON rather than a traceback."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _api_error(exc):
    return JsonResponse({'error': exc.message}, status=exc.status)


def _api_species(request):
    species = (request.GET.get('species') or 'human').lower()
    if species not in API_SPECIES:
        raise ApiError(f"unknown species '{species}'; expected one of "
                       f"{', '.join(API_SPECIES)}")
    return species


def _api_pagination(request):
    try:
        page = int(request.GET.get('page', 1))
        page_size = int(request.GET.get('page_size', API_DEFAULT_PAGE_SIZE))
    except ValueError:
        raise ApiError('page and page_size must be whole numbers')
    if page < 1:
        raise ApiError('page starts at 1')
    if page_size < 1:
        raise ApiError('page_size must be at least 1')
    if page_size > API_MAX_PAGE_SIZE:
        raise ApiError(f'page_size may not exceed {API_MAX_PAGE_SIZE}')
    return page, page_size


def _api_region(request):
    """Parse the optional genomic interval into (chr, start, end)."""
    raw = (request.GET.get('region') or '').strip()
    if raw:
        match = API_REGION_RE.match(raw)
        if not match:
            raise ApiError("region should look like 'chr1:10000-20000'")
        return (match.group('chr').lower().replace('chrx', 'chrX').replace('chry', 'chrY'),
                int(match.group('start').replace(',', '')),
                int(match.group('end').replace(',', '')))

    chrom = (request.GET.get('chr') or '').strip()
    if not chrom:
        return None
    start, end = request.GET.get('start'), request.GET.get('end')
    if start is None or end is None:
        raise ApiError('chr needs both start and end; or use region=chr1:10000-20000')
    try:
        start, end = int(start), int(end)
    except ValueError:
        raise ApiError('start and end must be whole numbers')
    if start > end:
        raise ApiError('start must not be greater than end')
    return chrom, start, end


def _site_url(path):
    """
    Full public URL for a path on this site.

    Built from settings.SITE_URL rather than the request: behind the reverse
    proxy a request carries the internal host it was forwarded to, and a link
    to that is no use to the caller.
    """
    return settings.SITE_URL + path


def _api_page_url(request, page):
    """Absolute URL for another page of the same query, or None."""
    if page is None:
        return None
    params = request.GET.copy()
    params['page'] = page
    return _site_url(f'{request.path}?{params.urlencode()}')


def api_root(request):
    """Machine-readable index of the API."""
    base = _site_url(f'/api/{API_VERSION}/')
    return JsonResponse({
        'version': API_VERSION,
        'documentation': _site_url('/api/docs/'),
        'endpoints': {
            'regions': base + 'regions/',
            'transcription_factors': base + 'tfs/',
            'cell_types': base + 'cell-types/',
            'species': base + 'species/',
        },
        'notes': [
            'All responses are JSON.',
            f'Pages hold {API_DEFAULT_PAGE_SIZE} records by default, '
            f'{API_MAX_PAGE_SIZE} at most.',
            'Filters combine: a TF and a cell type must be satisfied by the '
            'same piece of evidence, not merely by the same region.',
        ],
    }, json_dumps_params={'indent': 2})


def api_species(request):
    """The assemblies held, with their headline figures."""
    results = []
    for species in API_SPECIES:
        stats = load_database_stats(species)
        totals = (stats or {}).get('totals', {})
        results.append({
            'species': species,
            'assembly': GENOME_BUILD.get(species),
            'regions': totals.get('regions'),
            'transcription_factors': totals.get('tfs'),
            'cell_types': totals.get('cell_tissues'),
        })
    return JsonResponse({'count': len(results), 'results': results},
                        json_dumps_params={'indent': 2})


def api_tfs(request):
    """Transcription factors available for a species, with region counts."""
    try:
        species = _api_species(request)
        page, page_size = _api_pagination(request)
    except ApiError as exc:
        return _api_error(exc)

    search = (request.GET.get('search') or '').strip()
    where, params = ['"tfbs" <> %s'], ['UNKNOWN']
    if search:
        where.append('"tfbs" ILIKE %s')
        params.append(f'%{search}%')
    clause = ' AND '.join(where)

    with connections[species].cursor() as cursor:
        cursor.execute(f'SELECT count(*) FROM "tfbs_name_counts" WHERE {clause}', params)
        count = cursor.fetchone()[0]
        cursor.execute(
            f'''SELECT "tfbs", "all_count", "tfbs_count", "predicted_tfbs_count"
                FROM "tfbs_name_counts" WHERE {clause}
                ORDER BY "tfbs" OFFSET %s LIMIT %s''',
            params + [(page - 1) * page_size, page_size])
        results = [{
            'name': name,
            'regions': total,
            'regions_chip_seq': chip,
            'regions_predicted': predicted,
        } for name, total, chip, predicted in cursor.fetchall()]

    return _api_paginated(request, count, page, page_size, results, species=species)


def api_cell_types(request):
    """Cell lines and tissues available for a species."""
    try:
        species = _api_species(request)
        page, page_size = _api_pagination(request)
    except ApiError as exc:
        return _api_error(exc)

    search = (request.GET.get('search') or '').strip()
    placeholders = ','.join(['%s'] * len(PLACEHOLDER_CELL_LABELS))
    where = [f'"cell_label" NOT IN ({placeholders})']
    params = list(PLACEHOLDER_CELL_LABELS)
    if search:
        where.append('"cell_label" ILIKE %s')
        params.append(f'%{search}%')
    clause = ' AND '.join(where)

    with connections[species].cursor() as cursor:
        cursor.execute(f'SELECT count(*) FROM "cell_dictionary" WHERE {clause}', params)
        count = cursor.fetchone()[0]
        cursor.execute(
            f'''SELECT "cell_label", "cell_class", "tissue"
                FROM "cell_dictionary" WHERE {clause}
                ORDER BY "cell_label" OFFSET %s LIMIT %s''',
            params + [(page - 1) * page_size, page_size])
        results = [{'name': label, 'class': cell_class, 'tissue': tissue}
                   for label, cell_class, tissue in cursor.fetchall()]

    return _api_paginated(request, count, page, page_size, results, species=species)


def api_regions(request):
    """
    Binding regions matching any combination of interval, TF, cell type and
    assay.  At least one filter is required -- the table has tens of millions
    of rows and an unfiltered scan helps nobody.
    """
    try:
        species = _api_species(request)
        page, page_size = _api_pagination(request)
        interval = _api_region(request)
    except ApiError as exc:
        return _api_error(exc)

    tf = (request.GET.get('tf') or '').strip() or None
    cell_type = (request.GET.get('cell_type') or '').strip() or None
    tfbs_type = (request.GET.get('tfbs_type') or 'all').lower()

    if tfbs_type not in API_TFBS_TYPES:
        return _api_error(ApiError(f"unknown tfbs_type '{tfbs_type}'; expected one of "
                                   f"{', '.join(API_TFBS_TYPES)}"))
    if not any((interval, tf, cell_type)):
        return _api_error(ApiError(
            'supply at least one of: region (or chr/start/end), tf, cell_type'))

    locations = [interval] if interval else None
    window = ((page - 1) * page_size, page_size)

    try:
        # The same choice of path the website's search makes: with a cell type
        # the filters have to hold on one piece of evidence, which only
        # tf_evidence can say; a TF on its own is answered from TFBS_name,
        # which is much the faster for the factors with millions of regions.
        id_range = _locations_id_range(species, locations) if locations else None
        if locations and id_range is None:
            ids_sql, ids_params = NO_REGION_IDS_SQL, []
        elif tf and not cell_type:
            ids_sql, ids_params = _tf_name_ids_sql([tf], tfbs_type)
            if id_range:
                ids_sql = (f'SELECT "ID" FROM ({ids_sql}) t '
                           f'WHERE "ID" BETWEEN %s AND %s')
                ids_params = ids_params + list(id_range)
        elif tf or cell_type or tfbs_type != 'all':
            ids_sql, ids_params = joint_region_ids_sql(
                species, [tf] if tf else None, cell_type, tfbs_type, id_range=id_range)
        else:
            ids_sql, ids_params = None, []

        if locations:
            condition, condition_params = _locations_condition(locations, 'q')
            if ids_sql is None:
                ids_sql = (f'SELECT q."ID" FROM "TFBS_position" q WHERE {condition} '
                           f'AND {_not_duplicate('q."ID"')}')
                ids_params = condition_params
            else:
                ids_sql = (f'SELECT q."ID" FROM "TFBS_position" q '
                           f'WHERE q."ID" IN ({ids_sql}) AND {condition}')
                ids_params = list(ids_params) + condition_params

        count = _cached_count(species, f'SELECT count(*) FROM ({ids_sql}) ids', ids_params)

        with connections[species].cursor() as cursor:
            cursor.execute(
                f'SELECT "ID" FROM ({ids_sql}) src ORDER BY "ID" OFFSET %s LIMIT %s',
                list(ids_params) + list(window))
            ids = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                '''SELECT p."seqnames", p."start", p."end", p."ID",
                          c."confident_score", i."importance_score"
                   FROM "TFBS_position" p
                   LEFT JOIN "tfbs_confident_score"  c ON c."id" = p."ID"
                   LEFT JOIN "tfbs_importance_score" i ON i."id" = p."ID"
                   WHERE p."ID" = ANY(%s)
                   ORDER BY p."ID"''', [ids])
            results = [{
                'id': region_id,
                'chr': seqnames,
                'start': start,
                'end': end,
                'confident_score': confident,
                'important_score': important,
                'details_url': _site_url(
                    f'/tfbs-details/{region_id}/?species={species}'),
            } for seqnames, start, end, region_id, confident, important
                in cursor.fetchall()]
    except DatabaseError as exc:
        # An enum the caller invented (a chromosome that does not exist, say)
        # reaches Postgres as a cast error; report it as a bad request.
        return _api_error(ApiError(str(exc).splitlines()[0]))

    return _api_paginated(request, count, page, page_size, results,
                          species=species, filters={
                              'region': f'{interval[0]}:{interval[1]}-{interval[2]}' if interval else None,
                              'tf': tf,
                              'cell_type': cell_type,
                              'tfbs_type': tfbs_type,
                          })


def _api_paginated(request, count, page, page_size, results, species=None, filters=None):
    pages = max(1, -(-count // page_size))
    body = {
        'count': count,
        'page': page,
        'page_size': page_size,
        'pages': pages,
        'next': _api_page_url(request, page + 1) if page < pages else None,
        'previous': _api_page_url(request, page - 1) if page > 1 else None,
        'results': results,
    }
    if species:
        body['species'] = species
    if filters:
        body['filters'] = {k: v for k, v in filters.items() if v is not None}
    return JsonResponse(body, json_dumps_params={'indent': 2})


def api_docs(request):
    """Human-readable API documentation."""
    return render(request, 'pages/api_docs.html', {
        'site_url': settings.SITE_URL,
        'default_page_size': API_DEFAULT_PAGE_SIZE,
        'max_page_size': API_MAX_PAGE_SIZE,
        'species': API_SPECIES,
        'tfbs_types': API_TFBS_TYPES,
    })


def get_proportion_info(tfbs_names, predicted_tfbs, cell_tissue_info, species='human'):
    """
    Calculate proportion information for TF names and cell/tissue based on CSV files.
    Returns a dictionary with proportion information showing total unique counts.
    """
    proportions = {
        'tf_names': '0/0',
        'predicted_tf_names': '0/0',
        'cell_tissue': '0/0'
    }
    
    # Determine file paths based on species
    tfbs_file = f"static/documents/tfbs_unique_{species}.csv"
    cell_tissue_file = f"static/documents/cell_tissue_unique_{species}.csv"
    
    # Get total counts from CSV files
    tfbs_total = 0
    cell_tissue_total = 0
    
    # Read TF names CSV
    if os.path.exists(tfbs_file):
        with open(tfbs_file, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            tfbs_list = [row['tfbs'] for row in reader]
            tfbs_total = len(tfbs_list)
    
    # Read cell/tissue CSV
    if os.path.exists(cell_tissue_file):
        with open(cell_tissue_file, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            cell_tissue_list = [row['cell_tissue'] for row in reader]
            cell_tissue_total = len(cell_tissue_list)
    
    # Calculate proportions for TF names (unique count)
    if tfbs_names and tfbs_total > 0:
        tfbs_items = [item.strip() for item in tfbs_names.split(',') if item.strip()]
        unique_tfbs = set(tfbs_items)  # Get unique TF names
        proportions['tf_names'] = f"{len(unique_tfbs)}/{tfbs_total}"
    
    # Calculate proportions for predicted TF names (unique count)
    if predicted_tfbs and tfbs_total > 0:
        predicted_items = [item.strip() for item in predicted_tfbs.split(',') if item.strip()]
        unique_predicted = set(predicted_items)  # Get unique predicted TF names
        proportions['predicted_tf_names'] = f"{len(unique_predicted)}/{tfbs_total}"
    
    # Calculate proportions for cell/tissue (unique count)
    if cell_tissue_info and cell_tissue_total > 0:
        cell_tissue_items = [item.strip() for item in cell_tissue_info.split(',') if item.strip()]
        unique_cell_tissue = set(cell_tissue_items)  # Get unique cell/tissue types
        proportions['cell_tissue'] = f"{len(unique_cell_tissue)}/{cell_tissue_total}"
    
    return proportions