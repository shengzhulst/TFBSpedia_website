"""
Build the per-TF summaries shown above the results of a TF search.

For every transcription factor this counts, over "tf_evidence":

  * regions, split into measured (ChIP-seq), predicted, and both
  * regions per chromosome
  * regions per cell line / tissue (the top ones are kept, plus how many there are)
  * regions per source database and assay
  * how many regions overlap promoters, enhancers, cCREs, transposable
    elements and the ENCODE blacklist -- with the same shares for the whole
    database, so a TF can be read against the background

and writes

    staticfiles/documents/tf_summary_{species}.json

which the site reads (home/tf_summary.py).  Nothing is written to the database.

It also writes

    staticfiles/documents/tf_cells_{species}.json

listing, for every TF, the cell lines and tissues it has data in and whether
that data is measured (ChIP-seq), predicted, or both.  The search form uses it
to offer only the cell lines a TF can actually be searched in.
The extra copies of duplicated regions ("tfbs_duplicate_region") are left out,
so the totals agree with what a search lists.

Re-run after loading new data:

    python instruction/make_tf_summaries.py            # both species
    python instruction/make_tf_summaries.py human       # just one
    python instruction/make_tf_summaries.py --cells-only  # only tf_cells_*.json (a few minutes)

Takes about 20 minutes for human and a minute for mouse.  The output
only depends on the database, so a file built on one machine can be copied to
another that holds the same database.
"""

import json
import os
import sys
import time
from datetime import date

import psycopg2

# Cell lines / tissues kept per TF, largest first.
TOP_CELLS = 12

# cell_dictionary labels that name no actual sample.
PLACEHOLDER_CELL_LABELS = {'UNKNOWN', 'MULTIPLE'}

SOURCE_NAMES = {'U': 'UM', 'B': 'UniBind', 'F': 'Factorbook',
                'E': 'ENCODE footprint', 'R': 'RegulomeDB'}
TECH_NAMES = {'C': 'ChIP-seq', 'A': 'ATAC-seq', 'D': 'DNase-seq'}

# Annotation link tables: key in the output -> (table, label).  A table the
# database does not have is skipped.
CONTEXT_TABLES = [
    ('promoter', 'TFBS_to_promoter', 'Promoters'),
    ('enhancer', 'TFBS_to_enhancer', 'Enhancers'),
    ('ccre', 'TFBS_to_cCREs', 'ENCODE cCREs'),
    ('te', 'TFBS_to_TE', 'Transposable elements'),
    ('blacklist', 'TFBS_to_blacklist', 'ENCODE blacklist'),
]

OUTPUT_DIR = os.path.join('staticfiles', 'documents')
DB_NAMES = {'human': 'tfbspedia_human', 'mouse': 'tfbspedia_mouse'}
DB_CONFIG = dict(user='postgres', password='', host='localhost', port='5432')

NOT_DUPLICATE = ('NOT EXISTS (SELECT 1 FROM "tfbs_duplicate_region" dup '
                 'WHERE dup."ID" = e."region_id")')


def chromosome_order(name):
    tail = name[3:] if name.startswith('chr') else name
    return (0, int(tail), '') if tail.isdigit() else (1, 0, tail)


def build(species):
    started = time.time()
    conn = psycopg2.connect(dbname=DB_NAMES[species], **DB_CONFIG)
    conn.set_session(readonly=True, autocommit=True)
    cur = conn.cursor()
    # These are whole-table aggregates: give them memory to hash in, which the
    # site's own connections deliberately do not have.
    cur.execute("SET work_mem = '1GB'")
    cur.execute("SET max_parallel_workers_per_gather = 4")

    def rows(sql, params=None):
        cur.execute(sql, params)
        return cur.fetchall()

    tables = {r[0] for r in rows(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    context = [(key, table, label) for key, table, label in CONTEXT_TABLES
               if table in tables]

    tfs = {tf_id: {'symbol': symbol, 'entity_type': entity_type, 'dbd': dbd or '',
                   'hgnc_id': hgnc or '', 'ensembl_gene_id': ensembl or '',
                   'entrez_id': entrez or '', 'gene_group': group or ''}
           for tf_id, symbol, entity_type, dbd, hgnc, ensembl, entrez, group in rows(
               'SELECT "tf_id", "tf_symbol", "entity_type", "dbd", "hgnc_id", '
               '"ensembl_gene_id", "entrez_id", "gene_group" FROM "tf_dictionary"')}
    cells = dict(rows('SELECT "cell_id", "cell_label" FROM "cell_dictionary"'))

    partitions = [r[0] for r in rows(
        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'tf_evidence'::regclass")]
    partitions.sort(key=lambda name: chromosome_order(name.replace('tf_evidence_', '')))

    totals = {}        # tf_id -> [regions, measured, predicted, both, *context]
    by_chrom = {}      # tf_id -> {chromosome: regions}
    by_cell = {}       # tf_id -> {cell_id: regions}
    by_source = {}     # tf_id -> {(source, tech): regions}

    for partition in partitions:
        low, high = rows(f'SELECT min("region_id"), max("region_id") FROM "{partition}"')[0]
        if low is None:
            continue
        # The partition is named after its chromosome, but in lower case.
        chromosome = rows('SELECT "seqnames"::text FROM "TFBS_position" WHERE "ID" = %s',
                          [low])[0][0]
        print(f'[{species}] {chromosome} ...', flush=True)

        joins = ' '.join(
            f'LEFT JOIN (SELECT DISTINCT "ID" AS id FROM "{table}" '
            f'WHERE "ID" BETWEEN {low} AND {high}) {key} ON {key}.id = pairs."region_id"'
            for key, table, _ in context)
        counts = ''.join(f', count({key}.id)' for key, _, _ in context)
        for row in rows(f'''
            WITH pairs AS MATERIALIZED (
                SELECT e."tf_id", e."region_id",
                       bool_or(e."evidence" = 'b') AS b,
                       bool_or(e."evidence" = 'p') AS p
                FROM "{partition}" e WHERE {NOT_DUPLICATE}
                GROUP BY e."tf_id", e."region_id")
            SELECT pairs."tf_id", count(*), count(*) FILTER (WHERE b),
                   count(*) FILTER (WHERE p), count(*) FILTER (WHERE b AND p){counts}
            FROM pairs {joins}
            GROUP BY pairs."tf_id"'''):
            tf_id, values = row[0], row[1:]
            total = totals.setdefault(tf_id, [0] * len(values))
            for i, value in enumerate(values):
                total[i] += value
            by_chrom.setdefault(tf_id, {})[chromosome] = values[0]

        for tf_id, cell_id, n in rows(f'''
            SELECT "tf_id", "cell_id", count(*) FROM (
                SELECT DISTINCT e."tf_id", e."cell_id", e."region_id"
                FROM "{partition}" e WHERE {NOT_DUPLICATE}) t
            GROUP BY 1, 2'''):
            per_cell = by_cell.setdefault(tf_id, {})
            per_cell[cell_id] = per_cell.get(cell_id, 0) + n

        for tf_id, source, tech, n in rows(f'''
            SELECT "tf_id", "source", "tech", count(*) FROM (
                SELECT DISTINCT e."tf_id", e."source", e."tech", e."region_id"
                FROM "{partition}" e WHERE {NOT_DUPLICATE}) t
            GROUP BY 1, 2, 3'''):
            per_source = by_source.setdefault(tf_id, {})
            per_source[(source, tech)] = per_source.get((source, tech), 0) + n

    # The same shares for every region in the database, as the background.
    print(f'[{species}] database-wide background ...', flush=True)
    all_regions = rows(
        'SELECT (SELECT count(*) FROM "TFBS_position") - '
        '(SELECT count(*) FROM "tfbs_duplicate_region")')[0][0]
    background = {}
    for key, table, _ in context:
        background[key] = rows(
            f'SELECT count(*) FROM (SELECT DISTINCT "ID" FROM "{table}") t '
            f'WHERE NOT EXISTS (SELECT 1 FROM "tfbs_duplicate_region" dup '
            f'WHERE dup."ID" = t."ID")')[0][0]

    chromosomes = sorted({c for per in by_chrom.values() for c in per}, key=chromosome_order)
    ranked = sorted(
        (tf_id for tf_id in totals
         if tfs.get(tf_id, {}).get('entity_type') in ('TF', 'TF_complex')),
        key=lambda tf_id: -totals[tf_id][0])
    rank = {tf_id: i + 1 for i, tf_id in enumerate(ranked)}

    summaries = {}
    for tf_id, total in totals.items():
        info = tfs.get(tf_id)
        if info is None or total[0] == 0:
            continue
        named_cells = sorted(
            ((cells.get(cell_id, str(cell_id)), n)
             for cell_id, n in by_cell.get(tf_id, {}).items()
             if cells.get(cell_id) not in PLACEHOLDER_CELL_LABELS),
            key=lambda item: (-item[1], item[0]))
        sources = sorted(by_source.get(tf_id, {}).items(), key=lambda item: -item[1])
        summaries[str(tf_id)] = {
            **info,
            'rank': rank.get(tf_id),
            'regions': total[0],
            'measured': total[1],
            'predicted': total[2],
            'both': total[3],
            'context': {key: total[4 + i] for i, (key, _, _) in enumerate(context)},
            'chromosomes': [by_chrom[tf_id].get(c, 0) for c in chromosomes],
            'n_cells': len(named_cells),
            'top_cells': [[label, n] for label, n in named_cells[:TOP_CELLS]],
            'sources': [[SOURCE_NAMES.get(source, source), TECH_NAMES.get(tech, tech), n]
                        for (source, tech), n in sources],
        }

    result = {
        'species': species,
        'generated': date.today().isoformat(),
        'chromosomes': chromosomes,
        'context_labels': {key: label for key, _, label in context},
        'ranked_tfs': len(ranked),
        'background': {'regions': all_regions, 'context': background},
        'tfs': summaries,
    }
    path = os.path.join(OUTPUT_DIR, f'tf_summary_{species}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(result, f, separators=(',', ':'))
    print(f'[{species}] {len(summaries)} TFs written to {path} '
          f'in {(time.time() - started) / 60:.1f} min')
    conn.close()


def build_cells(species):
    """TF -> cell lines / tissues with data, for the search form's cell-line menu."""
    started = time.time()
    conn = psycopg2.connect(dbname=DB_NAMES[species], **DB_CONFIG)
    conn.set_session(readonly=True, autocommit=True)
    cur = conn.cursor()
    cur.execute("SET work_mem = '1GB'")
    cur.execute("SET max_parallel_workers_per_gather = 4")
    print(f'[{species}] TF x cell line pairs ...', flush=True)

    cur.execute('SELECT "cell_id", "cell_label" FROM "cell_dictionary"')
    # UNKNOWN stays in: sites whose source named no cell line are searchable
    # under it, and the menu offers it as "Unknown".
    labels = {cell_id: label for cell_id, label in cur.fetchall()
              if label and label != 'MULTIPLE'}
    cells = sorted(set(labels.values()))
    index = {label: i for i, label in enumerate(cells)}

    # Evidence per (TF, cell line): 1 = measured, 2 = predicted, 3 = both.
    cur.execute('''
        SELECT "tf_id", "cell_id",
               (bool_or("evidence" = 'b'))::int + 2 * (bool_or("evidence" = 'p'))::int
        FROM "tf_evidence" GROUP BY "tf_id", "cell_id"''')
    by_tf = {}
    for tf_id, cell_id, bits in cur.fetchall():
        if cell_id in labels:
            per_tf = by_tf.setdefault(tf_id, {})
            position = index[labels[cell_id]]
            per_tf[position] = per_tf.get(position, 0) | bits

    path = os.path.join(OUTPUT_DIR, f'tf_cells_{species}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'species': species, 'generated': date.today().isoformat(), 'cells': cells,
                   'tfs': {str(tf_id): sorted(per_tf.items()) for tf_id, per_tf in by_tf.items()}},
                  f, separators=(',', ':'))
    print(f'[{species}] {len(by_tf)} TFs, {sum(len(v) for v in by_tf.values())} TF x cell pairs '
          f'written to {path} in {(time.time() - started) / 60:.1f} min')
    conn.close()


def main():
    arguments = sys.argv[1:]
    cells_only = '--cells-only' in arguments
    wanted = [a for a in arguments if not a.startswith('--')] or ['mouse', 'human']
    for species in wanted:
        if species not in DB_NAMES:
            sys.exit(f'unknown species {species!r}; use human or mouse')
        if not cells_only:
            build(species)
        build_cells(species)


if __name__ == '__main__':
    main()
