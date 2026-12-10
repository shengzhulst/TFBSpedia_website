"""
Build the motif file behind the sequence logos shown above a TF search.

Downloads two public motif collections and keeps one matrix per TF from each:

  * JASPAR 2026 CORE, vertebrates, non-redundant   (https://jaspar.elixir.no)
  * HOCOMOCO v13 CORE, the primary motif of each TF (https://hocomoco13.autosome.org)

and writes

    staticfiles/documents/tf_motifs.json

keyed by upper-case TF symbol, each entry holding the matrix ID and the count
matrix (one [A, C, G, T] row per position).  The site draws the logos from
these counts itself, so no page view depends on either website being up.

Needs internet access; the site does not.  Re-run only to pick up a new
release of either collection:

    python instruction/make_tf_motifs.py
"""

import json
import os
import re
import urllib.request

JASPAR_URL = ('https://jaspar.elixir.no/download/data/2026/CORE/'
              'JASPAR2026_CORE_vertebrates_non-redundant_pfms_jaspar.txt')
HOCOMOCO_URL = ('https://hocomoco13.autosome.org/final_bundle/hocomoco13/H13CORE/'
                'H13CORE_annotation.jsonl')
OUTPUT = os.path.join('staticfiles', 'documents', 'tf_motifs.json')


def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'motif-file-builder'})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read().decode('utf-8')


def jaspar_matrices(text):
    """(matrix ID, TF name, [[A, C, G, T], ...]) for each record."""
    for block in text.strip().split('>')[1:]:
        lines = block.strip().split('\n')
        matrix_id, name = lines[0].split('\t')[:2]
        rows = [[int(float(v)) for v in re.findall(r'[\d.]+', line.split('[')[1])]
                for line in lines[1:5]]
        yield matrix_id, name.strip(), [list(column) for column in zip(*rows)]


def main():
    motifs = {}

    # JASPAR: several matrices can carry one TF name; the lowest accession is
    # the long-standing profile for that TF, so it wins.
    records = sorted(jaspar_matrices(fetch(JASPAR_URL)), key=lambda r: r[0])
    for matrix_id, name, counts in records:
        entry = motifs.setdefault(name.upper(), {})
        entry.setdefault('jaspar', {'id': matrix_id, 'name': name, 'counts': counts})
    n_jaspar = sum('jaspar' in m for m in motifs.values())

    # HOCOMOCO: subtype 0 is the primary motif of a TF.
    n_hocomoco = 0
    for line in fetch(HOCOMOCO_URL).splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get('subtype_order') != 0:
            continue
        symbols = {record['tf']}
        for species in (record.get('masterlist_info', {}).get('species') or {}).values():
            if species.get('gene_symbol'):
                symbols.add(species['gene_symbol'])
        motif = {'id': record['name'], 'quality': record.get('quality', ''),
                 'counts': [[round(v) for v in row] for row in record['pcm']]}
        for symbol in {s.upper() for s in symbols}:
            if 'hocomoco' not in motifs.setdefault(symbol, {}):
                motifs[symbol]['hocomoco'] = motif
                n_hocomoco += 1

    with open(OUTPUT, 'w', encoding='utf-8') as f:
        json.dump({'jaspar_release': 'JASPAR 2026 CORE', 'hocomoco_release': 'HOCOMOCO v13 CORE',
                   'motifs': motifs}, f, separators=(',', ':'))
    print(f'{len(motifs)} TF symbols ({n_jaspar} with a JASPAR matrix, '
          f'{n_hocomoco} with a HOCOMOCO motif) written to {OUTPUT}')


if __name__ == '__main__':
    main()
