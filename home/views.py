from django.shortcuts import render, redirect
from django.db import connections
from django.conf import settings
import re, traceback, io, json, pickle
from rest_framework import viewsets, status
from rest_framework.response import Response
from .serializers import TFBSSerializer
import csv
from django.http import HttpResponse, StreamingHttpResponse
from django.contrib import messages
from django.urls import reverse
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


def joint_region_ids_sql(tf_names=None, cell_line=None, tfbs_type='all'):
    """
    Build a subquery selecting region IDs that satisfy every supplied filter on
    the same piece of evidence, plus its parameters.

    Names resolve through the dictionaries and their alias tables: the legacy
    tables use labels the v2 dictionaries sometimes carry only as an alias.
    Returns (None, None) when there is nothing to filter on.
    """
    conditions, params = [], []

    if tf_names:
        placeholders = ','.join(['%s'] * len(tf_names))
        conditions.append(
            'e."tf_id" IN ('
            '  SELECT "tf_id" FROM "tf_dictionary" WHERE "tf_symbol" IN (' + placeholders + ')'
            '  UNION'
            '  SELECT "tf_id" FROM "tf_alias"'
            '  WHERE upper("raw_name") IN (' + placeholders + ') AND "tf_id" IS NOT NULL)'
        )
        params += list(tf_names) + [name.upper() for name in tf_names]

    if cell_line:
        conditions.append(
            'e."cell_id" IN ('
            '  SELECT "cell_id" FROM "cell_dictionary" WHERE "cell_label" = %s'
            '  UNION'
            '  SELECT "cell_id" FROM "cell_alias"'
            '  WHERE upper("raw_cell") = upper(%s) AND "cell_id" IS NOT NULL)'
        )
        params += [cell_line, cell_line]

    evidence = EVIDENCE_FOR_TFBS_TYPE.get(tfbs_type)
    if evidence:
        conditions.append('e."evidence" = %s')
        params.append(evidence)

    if not conditions:
        return None, None

    sql = ('SELECT DISTINCT e."region_id" AS "ID" FROM "tf_evidence" e WHERE '
           + ' AND '.join(conditions))
    return sql, params


def joint_search(db_alias, tf_names=None, cell_line=None, tfbs_type='all',
                 locations=None, chromosome=None, request=None, no_pagination=False):
    """
    Run a search whose filters must all hold together; returns (rows, count).

    Used whenever a cell line is selected.  Without one the older TFBS_name path
    is equivalent and better optimised for very large TFs, so it stays in place.
    """
    ids_sql, ids_params = joint_region_ids_sql(tf_names, cell_line, tfbs_type)
    if ids_sql is None:
        return [], 0

    where = ['p."ID" IN (' + ids_sql + ')']
    where_params = list(ids_params)

    if chromosome:
        where.append('p."seqnames" = %s')
        where_params.append(chromosome)

    if locations:
        branches = []
        for chrom, start, end in locations:
            if start is None or end is None:
                branches.append('p."seqnames" = %s')
                where_params.append(chrom)
            else:
                branches.append('(p."seqnames" = %s AND p."start" >= %s AND p."end" <= %s)')
                where_params += [chrom, start, end]
        where.append('(' + ' OR '.join(branches) + ')')

    clause = ' AND '.join(where)

    with connections[db_alias].cursor() as cursor:
        cursor.execute('SELECT count(*) FROM "TFBS_position" p WHERE ' + clause,
                       where_params)
        total = cursor.fetchone()[0]

        sql = ('SELECT p."ID", p."seqnames", p."start", p."end" '
               'FROM "TFBS_position" p WHERE ' + clause + ' ORDER BY p."ID"')
        params = list(where_params)
        if not no_pagination:
            source = getattr(request, 'query_params', None)
            if source is None:
                source = request.GET if request is not None else {}
            offset = int(source.get('start', 0) or 0)
            limit = int(source.get('length', 25) or 25)
            sql += ' OFFSET %s LIMIT %s'
            params += [offset, limit]
        cursor.execute(sql, params)
        columns = [col[0] for col in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    return rows, total


def _get_name_condition_and_params(tf_name, tfbs_type):
    """Return (condition_sql_fragment, params_list) for TFBS_name filtering."""
    if tfbs_type == 'chip':
        return 'n."TFBS" = %s', [tf_name]
    elif tfbs_type == 'predicted':
        return 'n."predicted_TFBS" = %s', [tf_name]
    else:
        return '(n."TFBS" = %s OR n."predicted_TFBS" = %s)', [tf_name, tf_name]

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
    }
    return render(request, 'pages/index.html', context)

def search_results(request):
    query = request.GET.get('query', '')
    species = request.GET.get('species', 'human')
    cell_line = request.GET.get('cell_line', '')
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    # Just prepare the context for the template,
    # actual data will be loaded via AJAX from the API
    context = {
        'query': query,
        'species': species,
        'cell_line': cell_line,
        'tfbs_type': tfbs_type,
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
                print("Setting actions for ID:", result.get('ID'))  # Debug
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
# CSV downloads
#
# A download is unbounded -- a single TF such as ESR1 matches over a million
# regions -- so nothing here collects rows into a list or buffers the CSV in
# the response.  Doing either used to push the request past the reverse proxy's
# timeout and return "502 Proxy Error".
# ---------------------------------------------------------------------------

# "UNKNOWN" stands in for regions whose TF was never assigned; it is not a
# transcription factor, so it is left out of the TF list download.
PLACEHOLDER_TF_NAMES = {'UNKNOWN'}

DOWNLOAD_CSV_HEADER = ['Chromosome', 'Start', 'End', 'ID', 'Confident_Score', 'Important_Score']

# IDs taken from the ID cursor, and rows fetched, per round trip.  Keeping this
# small is what makes the row query a nested loop of index scans, which starts
# returning immediately, rather than a hash join that has to scan the 69M row
# position table and both score tables before emitting anything.
DOWNLOAD_CHUNK_SIZE = 10000


class _CsvEcho:
    """Minimal file-like sink so csv.writer hands each row back as a string."""

    def write(self, value):
        return value


def _tf_name_ids_sql(tf_names, tfbs_type):
    """
    Build a query selecting the distinct "TFBS_position" IDs bound by any of
    tf_names, in ID order, plus its parameters.

    Each UNION branch filters on a single "TFBS_name" column so it can be
    served by that column's ("column", "ID") index as an index-only scan whose
    output is already sorted -- the two branches then merge, no sort needed.
    A combined '"TFBS" = %s OR "predicted_TFBS" = %s' filter can use neither
    index and degrades into a full scan of the 200M+ row table.
    See instruction/sql_index_for_downloads.sql for the indexes.
    """
    placeholders = ','.join(['%s'] * len(tf_names))
    branches, params = [], []
    if tfbs_type != 'predicted':
        branches.append(f'SELECT "ID" FROM "TFBS_name" WHERE "TFBS" IN ({placeholders})')
        params += list(tf_names)
    if tfbs_type != 'chip':
        branches.append(f'SELECT "ID" FROM "TFBS_name" WHERE "predicted_TFBS" IN ({placeholders})')
        params += list(tf_names)
    # UNION, not UNION ALL: a region matched by both columns is emitted once.
    return '\nUNION\n'.join(branches), params


def _locations_ids_sql(locations):
    """
    Build a query selecting the "TFBS_position" IDs inside any of locations, a
    list of (chromosome, start, end) tuples.  A None start or end means "the
    whole chromosome".
    """
    branches, params = [], []
    for chromosome, start, end in locations:
        if start is None or end is None:
            branches.append('"seqnames" = %s')
            params += [chromosome]
        else:
            branches.append('("seqnames" = %s AND "start" >= %s AND "end" <= %s)')
            params += [chromosome, start, end]
    return f'SELECT "ID" FROM "TFBS_position" WHERE {" OR ".join(branches)}', params


def _restrict_ids_to_locations(ids_sql, ids_params, locations):
    """Narrow a region-ID subquery to the given genomic intervals."""
    branches, params = [], list(ids_params)
    for chrom, start, end in locations:
        if start is None or end is None:
            branches.append('q."seqnames" = %s')
            params.append(chrom)
        else:
            branches.append('(q."seqnames" = %s AND q."start" >= %s AND q."end" <= %s)')
            params += [chrom, start, end]
    sql = ('SELECT q."ID" FROM "TFBS_position" q WHERE q."ID" IN (' + ids_sql + ') '
           'AND (' + ' OR '.join(branches) + ')')
    return sql, params


def _download_rows_sql(chromosome=None):
    """SQL returning the CSV columns for one chunk of "TFBS_position" IDs."""
    # The score tables are joined here instead of being looked up afterwards:
    # the previous implementation gathered every ID first and then issued an
    # IN (...) list holding one literal per row, which for ESR1 meant a single
    # statement carrying more than a million literals.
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


def _stream_download_csv(db_alias, ids_sql, ids_params, filename,
                         chromosome=None, allowed_ids=None):
    """
    Stream a CSV attachment holding one row per region selected by ids_sql.

    Deliberately two phases.  A server-side cursor walks the matching IDs in ID
    order, and each chunk of them is resolved to positions and scores by its own
    small query, so bytes reach the client within a second and keep flowing --
    a single joined query over a million IDs is planned as hash joins over the
    full tables and returns nothing at all for half a minute.

    Regions sharing exact coordinates are collapsed to one row, matching what
    the paginated search reports.  Such regions are usually but not always
    neighbours in ID order, so the coordinates seen so far are tracked in full;
    packing each one into a single int keeps that to a few tens of MB even for
    the largest TF, against the gigabyte the old collect-everything version
    needed.
    """
    allowed = set(allowed_ids) if allowed_ids is not None else None
    rows_sql = _download_rows_sql(chromosome)
    rows_params_tail = [chromosome] if chromosome else []

    # Declared outside the generator so a bad statement raises before any bytes
    # have been written, leaving only the fetching to response iteration.
    id_cursor = connections[db_alias].chunked_cursor()
    id_cursor.itersize = DOWNLOAD_CHUNK_SIZE
    try:
        id_cursor.execute(f'SELECT "ID" FROM ({ids_sql}) src ORDER BY "ID"', ids_params)
    except Exception:
        id_cursor.close()
        raise

    def rows():
        writer = csv.writer(_CsvEcho())
        yield writer.writerow(DOWNLOAD_CSV_HEADER)
        seen = set()
        chromosome_ids = {}
        try:
            with connections[db_alias].cursor() as cursor:
                while True:
                    ids = [row[0] for row in id_cursor.fetchmany(DOWNLOAD_CHUNK_SIZE)]
                    if not ids:
                        break
                    if allowed is not None:
                        ids = [i for i in ids if i in allowed]
                        if not ids:
                            continue
                    cursor.execute(rows_sql, [ids] + rows_params_tail)
                    for seqnames, start, end, tfbs_id, confident, important in cursor.fetchall():
                        chromosome_id = chromosome_ids.setdefault(seqnames, len(chromosome_ids))
                        key = (chromosome_id << 64) | (start << 32) | end
                        if key in seen:
                            continue
                        seen.add(key)
                        yield writer.writerow([
                            seqnames, start, end, tfbs_id,
                            '' if confident is None else confident,
                            '' if important is None else important,
                        ])
        finally:
            # Also reached when the client disconnects part way through.
            id_cursor.close()

    response = StreamingHttpResponse(rows(), content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _empty_download_csv(filename):
    """A header-only CSV, for filters that cannot match anything."""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    csv.writer(response).writerow(DOWNLOAD_CSV_HEADER)
    return response


def download_results(request):
    query = request.GET.get('query', '')
    species = request.GET.get('species', 'human')
    chromosome = request.GET.get('chromosome', '')
    cell_line = request.GET.get('cell_line', '') or None
    tfbs_type = request.GET.get('tfbs_type', '') or 'all'

    db_alias = 'human' if species == 'human' else 'mouse'

    if cell_line:
        # Cell line selected: the TF, the cell line and the assay all have to
        # hold on the same evidence row, which only tf_evidence can express.
        locations = [parse_genomic_location(query)] if is_genomic_location(query) else None
        ids_sql, ids_params = joint_region_ids_sql(
            None if locations else [query], cell_line, tfbs_type)
        if locations:
            ids_sql, ids_params = _restrict_ids_to_locations(ids_sql, ids_params, locations)
    elif is_genomic_location(query):
        ids_sql, ids_params = _locations_ids_sql([parse_genomic_location(query)])
    else:
        ids_sql, ids_params = _tf_name_ids_sql([query], tfbs_type)

    return _stream_download_csv(
        db_alias, ids_sql, ids_params, 'search_results.csv',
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
        print(important_score)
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
    print(db_alias)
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
        print(overlap_annotations)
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
def is_genomic_location(query):
    # Check for full genomic location (chrN,start,end)
    pattern = r'^chr\d+,\d+,\d+$'
    if bool(re.match(pattern, query)):
        return True
    # Check for chromosome-only query (chrN)
    pattern_chr = r'^chr\d+$'
    return bool(re.match(pattern_chr, query))

def parse_genomic_location(query):
    if ',' in query:
        parts = query.split(',')
        chromosome = parts[0]
        start = int(parts[1])
        end = int(parts[2])
        return chromosome, start, end
    else:
        # For chromosome-only queries
        return query, None, None

def search_by_location(db_alias, chromosome, start, end, request, no_pagination=False, cell_line=None):
    if cell_line:
        return joint_search(db_alias, cell_line=cell_line,
                            locations=[(chromosome, start, end)],
                            request=request, no_pagination=no_pagination)

    allowed_ids = None

    try:
        with connections[db_alias].cursor() as cursor:
            if not no_pagination:
                offset = int(getattr(request, 'query_params', request.GET).get('start', 0))
                limit = int(getattr(request, 'query_params', request.GET).get('length', 25))

            # Chromosome-only search
            if start is None or end is None:
                if allowed_ids is not None:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s AND "ID" = ANY(%s)
                    """, [chromosome, allowed_ids])
                else:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s
                    """, [chromosome])
                count = cursor.fetchone()[0]

                if no_pagination:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "ID" = ANY(%s)
                            ORDER BY "start"
                        """, [chromosome, allowed_ids])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s
                            ORDER BY "start"
                        """, [chromosome])
                else:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "ID" = ANY(%s)
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, allowed_ids, offset, limit])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, offset, limit])
            else:
                # Genomic region search
                if allowed_ids is not None:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                        AND "ID" = ANY(%s)
                    """, [chromosome, start, end, allowed_ids])
                else:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                    """, [chromosome, start, end])
                count = cursor.fetchone()[0]

                if no_pagination:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            AND "ID" = ANY(%s)
                            ORDER BY "start"
                        """, [chromosome, start, end, allowed_ids])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            ORDER BY "start"
                        """, [chromosome, start, end])
                else:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            AND "ID" = ANY(%s)
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, start, end, allowed_ids, offset, limit])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, start, end, offset, limit])

            columns = [col[0] for col in cursor.description]
            raw_results = [dict(zip(columns, row)) for row in cursor.fetchall()]
            seen = set()
            results = []
            for row in raw_results:
                key = (row['seqnames'], row['start'], row['end'])
                if key not in seen:
                    seen.add(key)
                    results.append(row)
            return results, count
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

    allowed_ids = None

    name_cond, name_params = _get_name_condition_and_params(tf_name, tfbs_type)

    try:
        with connections[db_alias].cursor() as cursor:
            if allowed_ids is not None:
                # Use pre-built CSV count — avoids a full COUNT(*) DB query
                all_count = get_tf_count_from_csv(species, cell_line, tf_name, tfbs_type)
            else:
                cursor.execute("""
                    SELECT all_count, tfbs_count, predicted_tfbs_count
                    FROM tfbs_name_counts
                    WHERE tfbs = %s
                """, [tf_name])
                count_info = cursor.fetchone()
                if tfbs_type == 'chip':
                    all_count = count_info[1] if count_info else 0
                elif tfbs_type == 'predicted':
                    all_count = count_info[2] if count_info else 0
                else:
                    all_count = count_info[0] if count_info else 0

            if no_pagination:
                if allowed_ids is not None:
                    cursor.execute(f"""
                        SELECT DISTINCT
                            p."ID",
                            p."seqnames",
                            p."start",
                            p."end"
                        FROM "TFBS_position" p
                        WHERE p."ID" = ANY(%s)
                        AND EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {name_cond}
                        )
                    """, [allowed_ids] + name_params)
                else:
                    cursor.execute(f"""
                        SELECT DISTINCT
                            p."ID",
                            p."seqnames",
                            p."start",
                            p."end"
                        FROM "TFBS_position" p
                        WHERE EXISTS (
                            SELECT 1
                            FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {name_cond}
                        )
                    """, name_params)
            else:
                offset = int(request.query_params.get('start', 0))
                limit = int(request.query_params.get('length', 25))
                if allowed_ids is not None:
                    cursor.execute(f"""
                        SELECT DISTINCT
                            p."ID",
                            p."seqnames",
                            p."start",
                            p."end"
                        FROM "TFBS_position" p
                        WHERE p."ID" = ANY(%s)
                        AND EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {name_cond}
                        )
                        OFFSET %s LIMIT %s
                    """, [allowed_ids] + name_params + [offset, limit])
                else:
                    cursor.execute(f"""
                        SELECT DISTINCT
                            p."ID",
                            p."seqnames",
                            p."start",
                            p."end"
                        FROM "TFBS_position" p
                        WHERE EXISTS (
                            SELECT 1
                            FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {name_cond}
                        )
                        OFFSET %s LIMIT %s
                    """, name_params + [offset, limit])

            columns = [col[0] for col in cursor.description]
            raw_results = [dict(zip(columns, row)) for row in cursor.fetchall()]
            seen = set()
            results = []
            for row in raw_results:
                key = (row['seqnames'], row['start'], row['end'])
                if key not in seen:
                    seen.add(key)
                    results.append(row)
            return results, all_count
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

    allowed_ids = None

    placeholders = ','.join(['%s'] * len(tf_names))
    # Build the IN-based condition for multiple TF names
    if tfbs_type == 'chip':
        batch_name_cond = f'n."TFBS" IN ({placeholders})'
        batch_name_params = tf_names
    elif tfbs_type == 'predicted':
        batch_name_cond = f'n."predicted_TFBS" IN ({placeholders})'
        batch_name_params = tf_names
    else:
        batch_name_cond = f'(n."TFBS" IN ({placeholders}) OR n."predicted_TFBS" IN ({placeholders}))'
        batch_name_params = tf_names + tf_names

    try:
        with connections[db_alias].cursor() as cursor:
            # Get total count
            if allowed_ids is not None:
                # Use CSV count data — sum across all requested TF names
                total_count = sum(
                    get_tf_count_from_csv(species, cell_line, tf_name, tfbs_type)
                    for tf_name in tf_names
                )
            else:
                cursor.execute(f"""
                    SELECT all_count, tfbs_count, predicted_tfbs_count
                    FROM tfbs_name_counts
                    WHERE tfbs IN ({placeholders})
                """, tf_names)
                rows = cursor.fetchall()
                if tfbs_type == 'chip':
                    total_count = sum(r[1] for r in rows) if rows else 0
                elif tfbs_type == 'predicted':
                    total_count = sum(r[2] for r in rows) if rows else 0
                else:
                    total_count = sum(r[0] for r in rows) if rows else 0

            if no_pagination:
                if allowed_ids is not None:
                    cursor.execute(f"""
                        SELECT DISTINCT p."ID", p."seqnames", p."start", p."end"
                        FROM "TFBS_position" p
                        WHERE p."ID" = ANY(%s)
                        AND EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {batch_name_cond}
                        )
                    """, [allowed_ids] + batch_name_params)
                else:
                    cursor.execute(f"""
                        SELECT DISTINCT p."ID", p."seqnames", p."start", p."end"
                        FROM "TFBS_position" p
                        WHERE EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {batch_name_cond}
                        )
                    """, batch_name_params)
            else:
                offset = int(getattr(request, 'query_params', request.GET).get('start', 0))
                limit = int(getattr(request, 'query_params', request.GET).get('length', 25))
                if allowed_ids is not None:
                    cursor.execute(f"""
                        SELECT DISTINCT p."ID", p."seqnames", p."start", p."end"
                        FROM "TFBS_position" p
                        WHERE p."ID" = ANY(%s)
                        AND EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {batch_name_cond}
                        )
                        OFFSET %s LIMIT %s
                    """, [allowed_ids] + batch_name_params + [offset, limit])
                else:
                    cursor.execute(f"""
                        SELECT DISTINCT p."ID", p."seqnames", p."start", p."end"
                        FROM "TFBS_position" p
                        WHERE EXISTS (
                            SELECT 1 FROM "TFBS_name" n
                            WHERE n."ID" = p."ID"
                            AND {batch_name_cond}
                        )
                        OFFSET %s LIMIT %s
                    """, batch_name_params + [offset, limit])

            columns = [col[0] for col in cursor.description]
            raw_results = [dict(zip(columns, row)) for row in cursor.fetchall()]
            seen = set()
            results = []
            for row in raw_results:
                key = (row['seqnames'], row['start'], row['end'])
                if key not in seen:
                    seen.add(key)
                    results.append(row)
            return results, total_count

    except Exception as e:
        print(f"Database error in batch_search_by_tf_name: {str(e)}")
        raise

def batch_search_by_location(db_alias, locations, request=None, no_pagination=False, cell_line=None):
    """
    Batch search for multiple genomic locations using the same pattern as search_by_location.
    locations: list of tuples [(chromosome, start, end), ...]
    """
    if not locations:
        return [], 0

    if cell_line:
        return joint_search(db_alias, cell_line=cell_line, locations=locations,
                            request=request, no_pagination=no_pagination)

    allowed_ids = None

    print(locations)
    try:
        with connections[db_alias].cursor() as cursor:
            # Get pagination parameters if not no_pagination
            if not no_pagination and request:
                offset = int(getattr(request, 'query_params', request.GET).get('start', 0))
                limit = int(getattr(request, 'query_params', request.GET).get('length', 25))
            else:
                offset = 0
                limit = 25

            # Separate chromosome-only and region searches
            chr_only_searches = []
            region_searches = []

            for chromosome, start, end in locations:
                if start is None or end is None:
                    chr_only_searches.append(chromosome)
                else:
                    region_searches.append((chromosome, start, end))

            # Get total count
            total_count = 0

            # Count chromosome-only searches
            if chr_only_searches:
                chr_placeholders = ','.join(['%s'] * len(chr_only_searches))
                if allowed_ids is not None:
                    cursor.execute(f"""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" IN ({chr_placeholders}) AND "ID" = ANY(%s)
                    """, chr_only_searches + [allowed_ids])
                else:
                    cursor.execute(f"""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" IN ({chr_placeholders})
                    """, chr_only_searches)
                chr_count = cursor.fetchone()[0]
                total_count += chr_count

            # Count region searches
            for chromosome, start, end in region_searches:
                if allowed_ids is not None:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s AND "ID" = ANY(%s)
                    """, [chromosome, start, end, allowed_ids])
                else:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM "TFBS_position"
                        WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                    """, [chromosome, start, end])
                region_count = cursor.fetchone()[0]
                total_count += region_count

            # Get results
            all_results = []

            # Handle chromosome-only searches
            if chr_only_searches:
                chr_placeholders = ','.join(['%s'] * len(chr_only_searches))
                if no_pagination:
                    if allowed_ids is not None:
                        cursor.execute(f"""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" IN ({chr_placeholders}) AND "ID" = ANY(%s)
                            ORDER BY "seqnames", "start"
                        """, chr_only_searches + [allowed_ids])
                    else:
                        cursor.execute(f"""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" IN ({chr_placeholders})
                            ORDER BY "seqnames", "start"
                        """, chr_only_searches)
                else:
                    if allowed_ids is not None:
                        cursor.execute(f"""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" IN ({chr_placeholders}) AND "ID" = ANY(%s)
                            ORDER BY "seqnames", "start"
                            OFFSET %s LIMIT %s
                        """, chr_only_searches + [allowed_ids, offset, limit])
                    else:
                        cursor.execute(f"""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" IN ({chr_placeholders})
                            ORDER BY "seqnames", "start"
                            OFFSET %s LIMIT %s
                        """, chr_only_searches + [offset, limit])

                columns = [col[0] for col in cursor.description]
                chr_results = [dict(zip(columns, row)) for row in cursor.fetchall()]
                all_results.extend(chr_results)

            # Handle region searches
            for chromosome, start, end in region_searches:
                if no_pagination:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s AND "ID" = ANY(%s)
                            ORDER BY "start"
                        """, [chromosome, start, end, allowed_ids])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            ORDER BY "start"
                        """, [chromosome, start, end])
                else:
                    if allowed_ids is not None:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s AND "ID" = ANY(%s)
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, start, end, allowed_ids, offset, limit])
                    else:
                        cursor.execute("""
                            SELECT "ID", "seqnames", "start", "end"
                            FROM "TFBS_position"
                            WHERE "seqnames" = %s AND "start" >= %s AND "end" <= %s
                            ORDER BY "start"
                            OFFSET %s LIMIT %s
                        """, [chromosome, start, end, offset, limit])
                
                columns = [col[0] for col in cursor.description]
                region_results = [dict(zip(columns, row)) for row in cursor.fetchall()]
                all_results.extend(region_results)
            
            # Remove duplicates from combined results
            seen = set()
            results = []
            for row in all_results:
                key = (row['seqnames'], row['start'], row['end'])
                if key not in seen:
                    seen.add(key)
                    results.append(row)
            
            return results, total_count
            
    except Exception as e:
        print(f"Database error in batch_search_by_location: {str(e)}")
        raise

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

    return render(request, 'pages/about.html', {'summary': summary})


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

def parse_batch_file(file_content):
    """
    Parse uploaded file content to extract search queries.
    Supports both CSV and plain text formats.
    """
    queries = []
    
    # Remove UTF-8 BOM if present
    if file_content.startswith('\ufeff'):
        file_content = file_content[1:]
    
    lines = file_content.strip().split('\n')
    
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):  # Skip empty lines and comments
            continue
        
        # Clean up the line (remove any remaining BOM or special characters)
        if line:
            # Remove any leading/trailing whitespace and special characters
            clean_line = line.strip()
            # Remove any remaining BOM characters
            if clean_line.startswith('\ufeff'):
                clean_line = clean_line[1:].strip()
            
            # Remove trailing commas
            clean_line = clean_line.rstrip(',')
            
            if clean_line:  # Only process non-empty lines
                # Check if this is a genomic location first (after cleaning)
                if is_genomic_location(clean_line):
                    # It's a genomic location, use as-is
                    queries.append(clean_line)
                elif ',' in clean_line:
                    # It's CSV format, take first column
                    parts = clean_line.split(',')
                    csv_query = parts[0].strip()
                    if csv_query:
                        queries.append(csv_query)
                else:
                    # It's a plain text query
                    queries.append(clean_line)
    
    print(queries)
    return queries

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

        # One UNION-ed source so both kinds of query stream out of a single
        # ID-ordered scan, with regions matched twice emitted once.
        sources, source_params = [], []
        if tf_names:
            if cell_line:
                sql, params = joint_region_ids_sql(tf_names, cell_line, tfbs_type)
            else:
                sql, params = _tf_name_ids_sql(tf_names, tfbs_type)
            sources.append(sql)
            source_params += params
        if locations:
            if cell_line:
                sql, params = joint_region_ids_sql(None, cell_line, tfbs_type)
                sql, params = _restrict_ids_to_locations(sql, params, locations)
            else:
                sql, params = _locations_ids_sql(locations)
            sources.append(sql)
            source_params += params

        if not sources:
            return HttpResponse("No batch search data available", status=400)

        return _stream_download_csv(
            db_alias, '\nUNION\n'.join(sources), source_params,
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

# Module-level cache: species -> [cell label, ...]
_cell_tissue_cache = {}


def get_all_cell_tissues(request):
    """
    Return the cell lines and tissues that can actually be searched.

    Sourced from cell_dictionary rather than the legacy cell_tissue column,
    because the cell-line filter resolves names through that dictionary.  The
    legacy column carries labels the dictionary never had (mouse "ES" against
    its "EMBRYONIC STEM CELLS", for one), and offering those would put options
    in the menu that can only ever return nothing.
    """
    species = 'mouse' if request.GET.get('species') == 'mouse' else 'human'

    if species not in _cell_tissue_cache:
        db_alias = species
        placeholders = ','.join(['%s'] * len(PLACEHOLDER_CELL_LABELS))
        with connections[db_alias].cursor() as cursor:
            cursor.execute(f"""
                SELECT DISTINCT "cell_label"
                FROM "cell_dictionary"
                WHERE "cell_label" IS NOT NULL
                  AND "cell_label" NOT IN ({placeholders})
                ORDER BY "cell_label"
            """, list(PLACEHOLDER_CELL_LABELS))
            _cell_tissue_cache[species] = [row[0] for row in cursor.fetchall()]

    return JsonResponse({
        'success': True,
        'cell_tissues': _cell_tissue_cache[species],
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