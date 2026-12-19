"""
The per-TF summary shown above the results of a TF search.

Everything here is read from files built ahead of time, so showing a summary
costs a dictionary lookup:

    staticfiles/documents/tf_summary_{species}.json   instruction/make_tf_summaries.py
    staticfiles/documents/tf_motifs.json              instruction/make_tf_motifs.py
    staticfiles/documents/tf_cells_{species}.json     instruction/make_tf_summaries.py

A missing file only means the corresponding part of the panel is left out.
"""

import json
import os

DOCUMENTS_DIR = os.path.join('staticfiles', 'documents')

# TFs whose binding sites sit mostly in repetitive elements and rarely in open
# chromatin (TFBSpedia preprint, human data).  Searching one of them shows a
# note, because such sites are easy to over-interpret.
REPEAT_RICH_TFS = {
    'human': frozenset({
        'LMNB1', 'SRCAP', 'SNAI2', 'PHOX2B', 'ZNF146', 'ZNF697',
        'ZNF788', 'ZNF788P',      # the database lists ZNF788 as ZNF788P
        'ZNF334', 'ZNF438', 'ZNF518A', 'ZNF248', 'ZNF22', 'ZNF362', 'PRDM12',
        'ZNF384', 'ZNF366', 'ZNF486',
    }),
}

JASPAR_MATRIX_URL = 'https://jaspar.elixir.no/matrix/{id}/'
HOCOMOCO_MOTIF_URL = 'https://hocomoco13.autosome.org/motif/{id}'

_files = {}


def _load(name):
    """Parsed JSON document, read once per process; None when it is absent."""
    if name not in _files:
        path = os.path.join(DOCUMENTS_DIR, name)
        data = None
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, ValueError) as exc:
                print(f'[tf summary] could not read {path}: {exc}')
        else:
            print(f'[tf summary] {path} not found')
        _files[name] = data
    return _files[name]


def is_repeat_rich(species, tf_name):
    return tf_name.upper() in REPEAT_RICH_TFS.get(species, ())


def motifs_for(tf_name):
    """JASPAR and HOCOMOCO motifs for a TF symbol, each with a link to its page."""
    data = _load('tf_motifs.json')
    if not data:
        return None
    entry = data['motifs'].get(tf_name.upper(), {})
    found = {}
    if 'jaspar' in entry:
        found['jaspar'] = dict(entry['jaspar'], release=data.get('jaspar_release', 'JASPAR'),
                               url=JASPAR_MATRIX_URL.format(id=entry['jaspar']['id']))
    if 'hocomoco' in entry:
        found['hocomoco'] = dict(entry['hocomoco'],
                                 release=data.get('hocomoco_release', 'HOCOMOCO'),
                                 url=HOCOMOCO_MOTIF_URL.format(id=entry['hocomoco']['id']))
    return found


# tf_cells_*.json marks each (TF, cell line) pair 1 = measured, 2 = predicted,
# 3 = both; a TFBS type filter keeps the pairs carrying its bit.
EVIDENCE_BIT = {'chip': 1, 'predicted': 2}


def cells_for(species, tf_ids, tfbs_type='all'):
    """
    Labels of the cell lines and tissues in which any of the given TFs has
    data of the given TFBS type, or None when the file is missing (the caller
    then asks the database instead).
    """
    data = _load(f'tf_cells_{species}.json')
    if not data:
        return None
    wanted = EVIDENCE_BIT.get(tfbs_type, 3)
    found = set()
    for tf_id in tf_ids:
        for position, bits in data['tfs'].get(str(tf_id), ()):
            if bits & wanted:
                found.add(data['cells'][position])
    return found


def summary_for(species, tf_name, tf_ids):
    """
    Everything the summary panel needs for one TF, or None if there is nothing
    to show.  tf_ids are the tf_dictionary IDs the name resolves to; a summary
    is only given when that is exactly one TF, so the figures are never a
    silent mix of several.
    """
    data = _load(f'tf_summary_{species}.json')
    stats = None
    if data and len(tf_ids) == 1:
        stats = data['tfs'].get(str(tf_ids[0]))

    symbol = stats['symbol'] if stats else tf_name
    motifs = motifs_for(symbol) or motifs_for(tf_name)
    repeat_rich = is_repeat_rich(species, symbol) or is_repeat_rich(species, tf_name)
    if not stats and not motifs and not repeat_rich:
        return None

    summary = {
        'query': tf_name,
        'symbol': symbol,
        'species': species,
        'repeat_rich': repeat_rich,
        'motifs': motifs or {},
        'motifs_available': motifs is not None,
        'stats': stats,
    }
    if stats:
        summary.update({
            'chromosomes': data['chromosomes'],
            'context_labels': data.get('context_labels', {}),
            'background': data.get('background', {}),
            'ranked_tfs': data.get('ranked_tfs'),
            'generated': data.get('generated', ''),
        })
    return summary
