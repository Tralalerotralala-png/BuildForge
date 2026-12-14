"""Generate reviewable retry plans from local JSONL session logs. Never stops jobs."""
import argparse
import json
import statistics
from pathlib import Path


def _merge_active(dst, name, row):
    prev = dst.get(name)
    if prev is None:
        dst[name] = dict(row)
        return
    merged = dict(row)
    prev_sec = prev.get('seconds')
    cur_sec = row.get('seconds')
    if isinstance(prev_sec, (int, float)) and isinstance(cur_sec, (int, float)):
        merged['seconds'] = max(prev_sec, cur_sec)
    elif isinstance(prev_sec, (int, float)) and not isinstance(cur_sec, (int, float)):
        merged['seconds'] = prev_sec
    dst[name] = merged


def _sanitize_unit_name(name: str) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    p = Path(name)
    if '..' in p.parts or p.is_absolute() or p.name != name:
        return None
    return name


def analyze(lines, threshold=900, base_opt='1', expected_names=None):
    if threshold < 1 or str(base_opt) not in ('0', '1', '2'):
        raise ValueError('Invalid threshold or optimization')
    latest = {}
    seen_active = {}
    inferred_peak = {}
    completed = {}
    last = {}
    done = {}
    malformed = 0
    tail = None
    tail_start = None
    expected = set(expected_names) if expected_names is not None else None

    for line in lines:
        try:
            e = json.loads(line)
        except (ValueError, TypeError):
            malformed += 1
            continue
        if not isinstance(e, dict):
            malformed += 1
            continue
        if e.get('event') == 'phase' and str(e.get('message', '')).startswith('Checking toolchain'):
            latest.clear()
            seen_active.clear()
            inferred_peak.clear()
            completed.clear()
            done.clear()
            last = {}
            tail = None
            tail_start = None
        if e.get('event') == 'progress':
            last = e
            active = e.get('active_units', [])
            latest = (
                {
                    _sanitize_unit_name(x.get('name')):
                    x for x in active
                    if isinstance(x, dict) and _sanitize_unit_name(x.get('name')) is not None
                }
                if isinstance(active, list)
                else {}
            )
            for name, row in latest.items():
                if name:
                    _merge_active(seen_active, name, row)
            count = e.get('done')
            total = e.get('total')
            seconds = e.get('seconds')
            running = e.get('active')
            valid = (
                expected is not None
                and not latest
                and e.get('queued') == 0
                and type(count) is int
                and type(total) is int
                and type(running) is int
                and isinstance(seconds, (int, float))
                and seconds >= 0
                and total == len(expected)
                and count == len(done)
                and set(done) <= expected
                and running > 0
                and running == total - count
            )
            missing = frozenset(expected - set(done)) if valid else None
            if missing != tail or (tail_start is not None and seconds < tail_start):
                tail = missing
                tail_start = seconds if valid else None
            if valid and tail_start is None:
                tail_start = seconds
            if valid and tail and tail_start is not None:
                elapsed_tail = seconds - tail_start
                for name in tail:
                    sanitized_name = _sanitize_unit_name(name)
                    if sanitized_name and elapsed_tail > inferred_peak.get(sanitized_name, -1):
                        inferred_peak[sanitized_name] = elapsed_tail

        elif e.get('event') == 'unit' and isinstance(e.get('name'), str):
            name = _sanitize_unit_name(e['name'])
            if not name:
                continue
            state = e.get('state')
            done[name] = state
            latest.pop(name, None)
            if state in ('compiled', 'cached'):
                seen_active.pop(name, None)
                inferred_peak.pop(name, None)
            if state == 'compiled' and isinstance(e.get('seconds'), (int, float)):
                completed[name] = e['seconds']

    candidates_map = {}
    for name, row in seen_active.items():
        if done.get(name) not in ('compiled', 'cached'):
            candidates_map[name] = row
    return {'completed': completed, 'candidates': candidates_map}
