"""Recognize stalled source investigations from the tool journal."""

from collections import defaultdict


FINISH_WITH_FINDINGS = """
The harness detected sustained repeated reads with almost no new source coverage. Finish the requested answer now from the observed findings and citations
in the earlier task state and retained tool results. List any specific gaps as unverified.
Do not restart the investigation or reread sources just to reconfirm finished work.
Use the required final-answer tool if this run requires one.
"""

READS = frozenset(('read_file', 'read_document', 'get_evidence'))
BOOKKEEPING = frozenset(('list_evidence', 'search_files', 'glob_files', 'list_files',
                         'repo_map', 'repository_rules', 'update_plan', 'list_tasks'))


def _remember(ranges, start, end):
    if any(first <= start and end <= last for first, last in ranges):
        return True
    merged = []
    for first, last in sorted([*ranges, (start, end)]):
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    ranges[:] = merged
    return False


def stalled_read_windows(store, run_id, before_step, *, round_windows=False):
    """Return counts for two mostly redundant read windows, if any."""
    with store.connect() as db:
        boundaries = [before_step-4, before_step-8] if round_windows else [row[0] for row in db.execute("""
            SELECT json_extract(payload, '$.step') FROM events
            WHERE run_id=? AND type='context.compacted'
              AND json_extract(payload, '$.step') < ?
            ORDER BY seq DESC LIMIT 2
            """, (run_id, before_step))]
        if len(boundaries) != 2:
            return []
        calls = db.execute("""
            SELECT step,name,
                json_extract(args, '$.evidence_id') evidence_id,
                json_extract(result, '$.path') path,
                json_extract(result, '$.content_hash') version,
                json_extract(result, '$.offset') first_line,
                json_extract(result, '$.end_line') last_line
            FROM tool_calls WHERE run_id=? AND step<? AND status='succeeded'
            ORDER BY step,rowid
            """, (run_id, before_step)).fetchall()

    split, start = boundaries
    windows = [{'from_step': step, 'reads': 0, 'repeated': 0, 'other_work': False}
               for step in (start, split)]
    evidence_ids = set()
    coverage = defaultdict(list)
    for call in calls:
        name = call['name']
        repeated = False
        if name == 'get_evidence' and call['evidence_id']:
            repeated = call['evidence_id'] in evidence_ids
            evidence_ids.add(call['evidence_id'])
        elif name in READS and call['path'] and call['version'] and (
            isinstance(call['first_line'], int) and isinstance(call['last_line'], int)
            and call['last_line'] >= call['first_line']
        ):
            repeated = _remember(coverage[call['path'], call['version']],
                                 call['first_line'], call['last_line'])
        if call['step'] < start:
            continue
        window = windows[call['step'] >= split]
        if name in READS:
            window['reads'] += 1
            window['repeated'] += repeated
        elif name not in BOOKKEEPING:
            window['other_work'] = True

    if all(window['reads'] >= 4 and window['repeated'] * 4 >= window['reads'] * 3
           and not window['other_work'] for window in windows):
        return windows
    return []
