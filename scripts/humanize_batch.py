#!/usr/bin/env python3
"""HumanizeAI MCP: up to three candidates per batch, one-word repairs and contextual review."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import http.client
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
import uuid
import sys
import time


MAX_VERSIONS = 3
MAX_REQUEST_ATTEMPTS = 2  # Only retry a confirmed non-completion, never a quality rejection.
PASS_GRADES = ('PASS', 'C')
REPAIR_GRADES = ('A', 'B')

UNITS = re.compile(r'[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]|[^\s\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+')
PARAGRAPH = re.compile(r'\n[ \t]*\n(?:[ \t]*\n)*')
SENTENCE = re.compile(r'[.!?。！？][\"\u201d\u2019\)\]]*\s+$')


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def split_text(text, limit=200):
    """Return a prefix and chunks whose exact source reconstruction equals text."""
    if not 1 <= limit <= 200:
        raise ValueError('Batch limit must be between 1 and 200.')
    prefix = text[:len(text) - len(text.lstrip())]
    remaining = text[len(prefix):]
    chunks = []
    while remaining.strip():
        para = PARAGRAPH.search(remaining)
        end = para.start() if para else len(remaining)
        tokens = list(UNITS.finditer(remaining[:end]))
        if len(tokens) > limit:
            cut = tokens[limit].start()
            for i in range(limit, max(1, limit // 2), -1):
                boundary = tokens[i].start()
                if SENTENCE.search(remaining[:boundary]):
                    cut = boundary
                    break
            end = cut
        raw = remaining[:end]
        chunk = raw.rstrip()
        rest = remaining[len(chunk):]
        sep_len = len(rest) - len(rest.lstrip())
        sep = rest[:sep_len]
        if not chunk:
            raise ValueError('Unable to split source.')
        chunks.append({'index': len(chunks) + 1, 'input': chunk,
                       'after': sep, 'output': None, 'attempts': 0,
                       'versions': [], 'selected': None, 'comparison': ''})
        remaining = rest[sep_len:]
    if remaining:
        if chunks:
            chunks[-1]['after'] += remaining
        else:
            prefix += remaining
    return prefix, chunks


def save(path, job):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def load(job_dir):
    path = Path(job_dir).resolve() / 'job.json'
    job = json.loads(path.read_text(encoding='utf-8'))
    source = job['prefix'] + ''.join(c['input'] + c['after'] for c in job['chunks'])
    if job.get('version') not in (1, 2, 3) or digest(source) != job['source_sha256']:
        raise ValueError('Job source/version integrity check failed.')
    if any(c['index'] != i or not c['input'].strip() or
           len(UNITS.findall(c['input'])) > job['limit'] or
           (c['output'] is not None and not c['output'].strip())
           for i, c in enumerate(job['chunks'], 1)):
        raise ValueError('Invalid job chunk data.')
    job.setdefault('inflight', {})
    job.setdefault('review', None)
    if job['version'] == 1:
        # Treat a saved legacy result as a pending V1, never send it again just to grade it.
        for c in job['chunks']:
            c.update(versions=[], selected=None, comparison='')
        if job['review']:
            job['previous_review'] = job['review']
        job.update(version=3, review=None)
    if job['version'] == 2:
        # Keep completed or already started fourth rounds readable. If an old
        # task merely queued a fourth round, re-open V3 for a three-way choice.
        queued = [c for c in job['chunks'] if c['selected'] is None and len(c['versions']) == 3]
        if not (any(len(c['versions']) == 4 for c in job['chunks']) or
                any(c['output'] is not None or c['attempts'] or str(c['index']) in job['inflight']
                    for c in queued)):
            for c in queued:
                last = c['versions'].pop()
                c.update(output=last['text'], attempts=last['attempts'])
            job['version'] = 3
    validate_history(job)
    return path, job


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def round_limit(job):
    return 4 if job['version'] == 2 else MAX_VERSIONS


WORD = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*")
UNSPACED = re.compile(r'[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]')


def one_word_change(old, new):
    """Allow exactly one word substitution, insertion or deletion, with an adjacent space."""
    if old == new:
        return False
    # Without a tokenizer, a whole CJK sentence can look like one word.
    # Only admit a single-character correction inside such a span.
    if UNSPACED.search(old) or UNSPACED.search(new):
        if len(old) == len(new):
            changed = [(a, b) for a, b in zip(old, new) if a != b]
            if len(changed) == 1 and all(UNSPACED.fullmatch(t) for t in changed[0]):
                return True
    for longer, shorter in ((old, new), (new, old)):
        if len(longer) <= len(shorter):
            continue
        for word in WORD.finditer(longer):
            if UNSPACED.search(word.group()):
                continue
            a, b = word.span()
            if ((longer[b:b+1] == ' ' and longer[:a] + longer[b+1:] == shorter) or
                    (a and longer[a-1] == ' ' and longer[:a-1] + longer[b:] == shorter)):
                return True
    for word in WORD.finditer(old):
        a, b = word.span()
        end = b + len(new) - len(old)
        if (end > a and not UNSPACED.search(word.group()) and not UNSPACED.search(new[a:end])
                and old[:a] == new[:a] and old[b:] == new[end:]
                and WORD.fullmatch(new[a:end])):
            return True
    return False


def check_single_fix(text, fix):
    if (not isinstance(fix, dict) or set(fix) - {'before', 'after', 'start', 'category'} or
            fix.get('category') not in CATEGORIES or not nonempty(fix.get('before')) or
            not isinstance(fix.get('after'), str)):
        raise ValueError('single_fix needs category, before and after, with optional start.')
    before, after = fix['before'], fix['after']
    start = fix.get('start', text.find(before))
    if (type(start) is not int or start < 0 or text[start:start+len(before)] != before or
            ('start' not in fix and text.find(before, start+1) >= 0)):
        raise ValueError('single_fix must match the exact candidate once or have a correct local start.')
    new = text[:start] + after + text[start+len(before):]
    if not one_word_change(text, new):
        raise ValueError('single_fix must change exactly one word, without punctuation or other edits.')
    return start


def validate_history(job):
    """Every open batch belongs to one round. Graded candidates are append-only."""
    open_rounds = set()
    for c in job['chunks']:
        history = c['versions']
        n = len(history)
        selected = c['selected']
        if n > round_limit(job) or not 0 <= c['attempts'] <= MAX_REQUEST_ATTEMPTS:
            raise ValueError('Invalid version or request count.')
        for number, v in enumerate(history, 1):
            if (v['version'] != number or not nonempty(v['text']) or
                    not nonempty(v['reason']) or v['grade'] not in REPAIR_GRADES + PASS_GRADES or
                    not 0 <= v['attempts'] <= MAX_REQUEST_ATTEMPTS or
                    (number < n and v['grade'] in PASS_GRADES)):
                raise ValueError('Invalid version history or regeneration after passing.')
            if v.get('single_fix') is not None:
                if v['grade'] not in REPAIR_GRADES or number != n or selected != n or c['comparison']:
                    raise ValueError('A single-word repair must select this A/B candidate immediately.')
                check_single_fix(v['text'], v['single_fix'])
        settled = n and (history[-1]['grade'] in PASS_GRADES or history[-1].get('single_fix') is not None)
        if selected is None:
            if settled or n >= round_limit(job) or c['comparison']:
                raise ValueError('Batch needs a selection, not another submission.')
            open_rounds.add(n + 1)
        elif (type(selected) is not int or not 1 <= selected <= n or
              c['output'] != history[selected - 1]['text'] or
              (settled and (selected != n or c['comparison'])) or
              (not settled and (n != round_limit(job) or not nonempty(c['comparison'])))):
            raise ValueError('Selection does not match the graded versions.')
    if len(open_rounds) > 1:
        raise ValueError('Unfinished batches belong to different quality rounds.')


def open_batches(job):
    return [c for c in job['chunks'] if c['selected'] is None]


def quality_template(job):
    complete_generation(job)
    todo = open_batches(job)
    if not todo:
        raise ValueError('All batches have been selected. Continue to review-prepare.')
    return {'source_sha256': job['source_sha256'], 'round': len(todo[0]['versions']) + 1,
            'batches': [{'index': c['index'], 'source': c['input'], 'candidate': c['output'],
                         'previous': c['versions'], 'grade': '', 'reason': '',
                         'single_fix': None, 'best_version': None, 'comparison': ''} for c in todo]}


def prepare_quality(path, job):
    template = quality_template(job)
    folder = path.parent / 'quality'
    folder.mkdir(exist_ok=True)
    target = folder / f"round-{template['round']}-template.json"
    save(target, template)
    print(f"Grade {len(template['batches'])} batch(es) for V{template['round']}: {target}")


def apply_quality(path, job, report_path):
    """Bind the rating to the exact input, output and previous candidates for this round."""
    expected = quality_template(job)
    report = json.loads(Path(report_path).read_text(encoding='utf-8-sig'))
    if (not isinstance(report, dict) or not isinstance(report.get('batches'), list) or
            len(report['batches']) != len(expected['batches'])):
        raise ValueError('Grade all batches of this round exactly once.')
    number = expected['round']
    limit = round_limit(job)
    todo = open_batches(job)
    decisions = []
    for row, template in zip(report['batches'], expected['batches']):
        if not isinstance(row, dict):
            raise ValueError('A batch decision must be a JSON object.')
        grade, reason = row.get('grade'), row.get('reason')
        best, comparison = row.get('best_version'), row.get('comparison')
        if grade not in PASS_GRADES + REPAIR_GRADES or not nonempty(reason):
            raise ValueError('Each batch needs PASS, C, B or A and a specific reason.')
        fix = row.get('single_fix')
        if 'single_fix' not in row:  # A template from before the upgrade.
            del template['single_fix']
        if fix is not None:
            if grade not in REPAIR_GRADES or best is not None or comparison != '':
                raise ValueError('single_fix requires A/B and cannot be combined with comparison.')
            check_single_fix(template['candidate'], fix)
            template['single_fix'] = fix
            selected = number
        elif number == limit and grade in REPAIR_GRADES:
            if type(best) is not int or not 1 <= best <= limit or not nonempty(comparison):
                raise ValueError(f'Compare all {limit} failures, select best_version 1..{limit} and explain comparison.')
            selected = best
        else:
            if best is not None or comparison != '':
                raise ValueError('Only the last failed round allows explicit selection.')
            selected = number if grade in PASS_GRADES else None
        template.update(grade=grade, reason=reason, best_version=best, comparison=comparison)
        decisions.append((grade, reason, selected, comparison, fix))
    if json.dumps(report, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError('Stale or changed round, source, batch, candidate or history. Use quality-prepare.')
    for c, (grade, reason, selected, comparison, fix) in zip(todo, decisions):
        c['versions'].append({'version': number, 'text': c['output'], 'attempts': c['attempts'],
                              'grade': grade, 'reason': reason.strip()})
        if 'request_id' in c:
            c['versions'][-1]['request_id'] = c.pop('request_id')
        if fix is not None:
            c['versions'][-1]['single_fix'] = fix
        c['selected'] = selected
        c['comparison'] = comparison.strip()
        if selected is None:
            c.update(output=None, attempts=0)
        else:
            c['output'] = c['versions'][selected - 1]['text']
    job.update(review=None, last_error=None)
    validate_history(job)
    save(path, job)
    remaining = len(open_batches(job))
    print(f'V{number}: {len(todo) - remaining} selected, {remaining} need another version.')
    print('Run again for rejected batches only.' if remaining else 'All selected. Run review-prepare.')


def selection_details(job):
    complete_generation(job)
    if open_batches(job):
        raise ValueError('Batch grading is incomplete. Run quality-prepare and quality-apply first.')
    selections = []
    for c in job['chunks']:
        v = c['versions'][c['selected'] - 1]
        selections.append({'index': c['index'], 'selected': c['selected'], 'grade': v['grade'],
                           'reason': v['reason'], 'comparison': c['comparison'],
                           'versions': c['versions']})
    return selections


def review_metadata(job):
    selections = selection_details(job)
    return {'selection_sha256': digest(json.dumps(selections, ensure_ascii=False, sort_keys=True)),
            'required_repairs': [{k: item[k] for k in ('index', 'selected', 'grade', 'reason')}
                                 for item in selections if item['grade'] in REPAIR_GRADES]}


def suggested_repairs(job):
    """Translate a candidate-local anchor into the final merged draft, without altering the raw result."""
    offset = len(job['prefix'])
    for c in job['chunks']:
        v = c['versions'][c['selected'] - 1]
        fix = v.get('single_fix')
        if fix:
            start = check_single_fix(c['output'], fix)
            yield {**fix, 'start': offset + start, 'batch': c['index'], 'grade': v['grade'],
                   'reason': v['reason'], 'evidence': '', 'reader_impact': '',
                   'introduced_by_service': False, 'certain_error': False,
                   'material_impact': False, 'necessity_rechecked': False, 'structure_changed': False}
        offset += len(c['output']) + len(c['after'])


REVIEW_VERSION = 3
REVIEW_CHECKS = ('full_source', 'full_candidate_output', 'logic_and_causality',
                 'facts_and_meaning', 'global_context_and_boundaries',
                 'omissions_and_references', 'necessary_edits_only',
                 'original_structure_preserved_or_justified', 'source_issues_separated',
                 'grammar_and_spelling', 'register_and_readability', 'selected_issues_addressed')
CATEGORIES = {'logic', 'fact', 'context', 'omission', 'reference', 'terminology',
              'grammar', 'spelling', 'register', 'readability'}


def complete_generation(job):
    if any(c['output'] is None for c in job['chunks']):
        raise ValueError('Generation is incomplete.')
    if job.get('pending') is not None or job.get('inflight'):
        raise ValueError('Pending generation requests remain; review/export must wait for resolution.')


def merged(job, field):
    return job['prefix'] + ''.join(c[field] + c['after'] for c in job['chunks'])


def write_text_exact(path, text):
    with path.open('w', encoding='utf-8', newline='') as stream:
        stream.write(text)


def read_text_exact(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        return stream.read()


def prepare_review(path, job):
    metadata = review_metadata(job)
    folder = path.parent / 'review'
    folder.mkdir(exist_ok=True)
    source, raw = merged(job, 'input'), merged(job, 'output')
    template = {'version': REVIEW_VERSION, **metadata, 'source_sha256': digest(source),
                'candidate_sha256': digest(raw),
                'checks': {name: False for name in REVIEW_CHECKS},
                'summary': '', 'edits': list(suggested_repairs(job)), 'unresolved': [],
                'source_notes': [], 'observations': []}
    # The stable source/raw snapshots are regenerated; authored reports are retained.
    write_text_exact(folder / 'source.txt', source)
    write_text_exact(folder / 'candidate-raw.txt', raw)
    save(folder / 'selections.json', selection_details(job))
    template_path = folder / 'report-template.json'
    save(template_path, template)
    print('Review required. Read full source and candidate text, then follow the skill review protocol.')
    print('Review folder: ' + str(folder))


def current_report(report):
    """Translate legacy field names without modifying an already signed report."""
    def rename(mapping, old, new):
        if isinstance(mapping, dict) and old in mapping:
            copy = dict(mapping)
            if new in copy:
                raise ValueError('Conflicting report fields.')
            copy[new] = copy.pop(old)
            return copy
        return mapping

    updated = dict(rename(report, 'website_sha256', 'candidate_sha256'))
    updated['checks'] = rename(updated.get('checks'), 'full_website_output', 'full_candidate_output')
    if isinstance(updated.get('edits'), list):
        updated['edits'] = [rename(e, 'introduced_by_website', 'introduced_by_service') for e in updated['edits']]
    return updated


def apply_report(job, report):
    metadata = review_metadata(job)
    source, raw = merged(job, 'input'), merged(job, 'output')
    if report.get('version') != REVIEW_VERSION:
        raise ValueError('Regenerate the review template and review under policy v3; candidates are retained.')
    if any(report.get(key) != value for key, value in metadata.items()):
        raise ValueError('The selection or required repair list changed. Regenerate the review template.')
    if report.get('source_sha256') != digest(source) or report.get('candidate_sha256') != digest(raw):
        raise ValueError('Review belongs to a different source or candidate.')
    checks = report.get('checks')
    if not isinstance(checks, dict) or any(checks.get(name) is not True for name in REVIEW_CHECKS):
        raise ValueError('Full contextual review checks have not all been confirmed.')
    if not isinstance(report.get('summary'), str) or not report['summary'].strip():
        raise ValueError('A substantive review summary is required, including for zero edits.')
    edits, unresolved = report.get('edits'), report.get('unresolved')
    if not isinstance(edits, list):
        raise ValueError('Edits must be a list.')
    for name in ('unresolved', 'source_notes', 'observations'):
        notes = report.get(name)
        if not isinstance(notes, list) or any(not isinstance(x, str) or not x.strip() for x in notes):
            raise ValueError(f'{name} must be a list of nonempty text findings.')
    located = []
    for number, edit in enumerate(edits, 1):
        if not isinstance(edit, dict) or edit.get('category') not in CATEGORIES:
            raise ValueError(f'Edit {number}: invalid category.')
        if edit.get('grade') not in REPAIR_GRADES:
            raise ValueError(f'Edit {number}: only A/B problems can be corrected.')
        for key in ('before', 'after', 'reason', 'evidence', 'reader_impact'):
            if not isinstance(edit.get(key), str):
                raise ValueError(f'Edit {number}: {key} must be text.')
        before, after = edit['before'], edit['after']
        if not before or before == after or any(not edit[k].strip() for k in ('reason', 'evidence', 'reader_impact')):
            raise ValueError(f'Edit {number}: supply a real change, reason, evidence and concrete reader impact.')
        for key in ('introduced_by_service', 'certain_error', 'material_impact', 'necessity_rechecked'):
            if edit.get(key) is not True:
                raise ValueError(f'Edit {number}: {key} must be explicitly confirmed before automatic repair.')
        if type(edit.get('structure_changed')) is not bool:
            raise ValueError(f'Edit {number}: declare whether sentence structure changes.')
        if edit['structure_changed'] and (not isinstance(edit.get('structure_reason'), str) or not edit['structure_reason'].strip()):
            raise ValueError(f'Edit {number}: explain why wording-only repair cannot fix the error.')
        if 'start' in edit:
            start = edit['start']
            if type(start) is not int or start < 0 or raw[start:start + len(before)] != before:
                raise ValueError(f'Edit {number}: start does not match the exact raw text.')
        else:
            start = raw.find(before)
            if start < 0 or raw.find(before, start + 1) != -1:
                raise ValueError(f'Edit {number}: before must occur once; widen the anchor or specify start.')
        located.append((start, start + len(before), after, number))
    located.sort()
    for left, right in zip(located, located[1:]):
        if left[1] > right[0]:
            raise ValueError('Review edits overlap. Combine the repair into one minimal replacement.')
    final = raw
    for start, end, after, _ in reversed(located):
        final = final[:start] + after + final[end:]
    if not final.strip():
        raise ValueError('Reviewed text cannot be empty.')
    if metadata['required_repairs'] and not unresolved:
        verify_repairs(job, report, metadata['required_repairs'])
    return final


def verify_repairs(job, report, required):
    """A long locating anchor is not evidence that the rejected batch was actually edited."""
    for fix in suggested_repairs(job):
        if not any(all(edit.get(k) == fix[k] for k in ('batch', 'start', 'before', 'after', 'category', 'grade', 'structure_changed'))
                   for edit in report['edits']):
            raise ValueError(f"Batch {fix['batch']} needs its recorded single-word repair or an unresolved finding.")
    spans = change_summary(job, report)['changed_spans']
    offset = len(job['prefix'])
    needed = {item['index']: item['grade'] for item in required}
    for c in job['chunks']:
        end = offset + len(c['output'])
        grade = needed.get(c['index'])
        if grade and not any(
                report['edits'][s['edit'] - 1]['grade'] == grade and
                (s['raw_start'] < end and s['raw_end'] > offset or
                 offset <= s['raw_start'] == s['raw_end'] <= end)
                for s in spans):
            raise ValueError(f"Batch {c['index']} still needs its selected grade {grade} repair or an unresolved finding.")
        offset = end + len(c['after'])


def change_summary(job, report):
    """Show actual changed spans, excluding unchanged text in locating anchors."""
    raw = merged(job, 'output')
    spans = []
    for number, edit in enumerate(report['edits'], 1):
        start = edit['start'] if 'start' in edit else raw.index(edit['before'])
        matcher = difflib.SequenceMatcher(None, edit['before'], edit['after'], autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != 'equal':
                spans.append({'edit': number, 'raw_start': start + i1, 'raw_end': start + i2,
                              'before': edit['before'][i1:i2], 'after': edit['after'][j1:j2]})
    return {'edit_count': len(report['edits']),
            'removed_characters': sum(len(x['before']) for x in spans),
            'added_characters': sum(len(x['after']) for x in spans),
            'structure_change_count': sum(x['structure_changed'] for x in report['edits']),
            'changed_spans': spans}


def record_review(path, job, report_path):
    report = json.loads(Path(report_path).read_text(encoding='utf-8-sig'))
    report = current_report(report)
    final = apply_report(job, report)
    changes = change_summary(job, report)
    folder = path.parent / 'review'
    folder.mkdir(exist_ok=True)
    save(folder / 'report.json', report)
    save(folder / 'change-summary.json', changes)
    write_text_exact(folder / 'corrected-draft.txt', final)
    job['review'] = {'status': 'applied', 'report_version': REVIEW_VERSION,
                     'source_sha256': report['source_sha256'],
                     'candidate_sha256': report['candidate_sha256'],
                     'report_sha256': digest(json.dumps(report, ensure_ascii=False, sort_keys=True)),
                     'draft_sha256': digest(final), 'edit_count': len(report['edits']),
                     'change_summary_sha256': digest(json.dumps(changes, ensure_ascii=False, sort_keys=True)),
                     'removed_characters': changes['removed_characters'],
                     'added_characters': changes['added_characters'],
                     'structure_change_count': changes['structure_change_count'],
                     'unresolved': report['unresolved'], 'final_read_note': None}
    save(path, job)
    print(f'Repairs applied: {len(report["edits"])}. Unresolved: {len(report["unresolved"])}.')
    print(f'Actual diff: {changes["removed_characters"]} removed / {changes["added_characters"]} added characters; {changes["structure_change_count"]} declared structure changes. Details: review/change-summary.json')
    print('Read corrected-draft.txt in full with its context before review-complete.')
    print('Draft SHA-256: ' + digest(final))


def checked_review(path, job, require_verified=False):
    complete_generation(job)
    review = job.get('review')
    if not isinstance(review, dict):
        raise ValueError('Mandatory contextual review is missing. Run review-prepare first.')
    folder = path.parent / 'review'
    report = json.loads((folder / 'report.json').read_text(encoding='utf-8-sig'))
    original = report
    report = current_report(report)
    final = apply_report(job, report)
    changes = change_summary(job, report)
    saved_changes = json.loads((folder / 'change-summary.json').read_text(encoding='utf-8-sig'))
    if (review.get('report_version') != REVIEW_VERSION or
            review.get('source_sha256') != report['source_sha256'] or
            review.get('candidate_sha256', review.get('website_sha256')) != report['candidate_sha256'] or
            review.get('report_sha256') != digest(json.dumps(original, ensure_ascii=False, sort_keys=True)) or
            review.get('draft_sha256') != digest(final) or
            read_text_exact(folder / 'corrected-draft.txt') != final or
            review.get('unresolved') != report['unresolved'] or
            saved_changes != changes or
            review.get('change_summary_sha256') != digest(json.dumps(changes, ensure_ascii=False, sort_keys=True))):
        raise ValueError('Review or draft changed. Reapply the review and reread the final draft.')
    if require_verified and (review.get('status') != 'verified' or report['unresolved'] or not review.get('final_read_note')):
        raise ValueError('Final reread is not confirmed, or unresolved findings remain.')
    return final


def finish_review(path, job, confirmed_sha256, note):
    final = checked_review(path, job)
    if job['review']['unresolved']:
        raise ValueError('Unresolved review findings remain; do not declare the workflow complete.')
    if confirmed_sha256 != digest(final) or not note.strip():
        raise ValueError('Confirm the exact reread draft hash and supply a final contextual reread note.')
    job['review']['status'] = 'verified'
    job['review']['final_read_note'] = note.strip()
    save(path, job)
    print('Contextual review, minimal repairs and final reread recorded. Final export is now allowed.')


def accept(path, job, index, text, version):
    c = job['chunks'][index - 1] if 1 <= index <= len(job['chunks']) else None
    if c is None or c['index'] != index or not text.strip():
        raise ValueError('Invalid index or empty output.')
    if (c['selected'] is not None or c['output'] is not None or
            version != len(c['versions']) + 1 or version > round_limit(job)):
        raise ValueError('Wrong version or batch already saved. Never replace a graded or pending result.')
    if job['pending'] is not None and job['pending']['index'] != index:
        raise ValueError('A different batch is pending; refusing to clear it.')
    pending = job['pending'] or job['inflight'].get(str(index))
    if pending and (pending['index'] != index or pending.get('version', 1) != version):
        raise ValueError('Result does not match the in-flight batch and version.')
    if not pending:
        raise ValueError('There is no corresponding pending request.')
    job['review'] = None
    c['output'] = text.strip()
    job.setdefault('inflight', {}).pop(str(index), None)
    job['pending'] = None
    job['last_error'] = None
    save(path, job)
    print(f'Saved batch {index}/{len(job["chunks"])} V{version}.', flush=True)


ENDPOINT = 'https://mcp2.humanizeai.pro/mcp'
PROTOCOL = '2025-06-18'
MAX_RESPONSE = 4 * 1024 * 1024


class FixedEndpoint(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('MCP redirected the request. Check service availability.')


def read_rpc(response, call_id, deadline):
    """Read a JSON reply or SSE events through the matching response, not until SSE closes."""
    def parse(data):
        message = json.loads(data)
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
            raise RuntimeError('Invalid MCP envelope.')
        if 'method' in message and 'id' not in message:
            return None  # Progress notification
        if message.get('id') != call_id or type(message.get('id')) is not type(call_id):
            raise RuntimeError('MCP response ID mismatch.')
        if 'error' in message:
            error = message['error']
            code = error.get('code') if isinstance(error, dict) else None
            raise RuntimeError(f'MCP RPC error {code if isinstance(code, int) else "unknown"}.')
        if not isinstance(message.get('result'), dict):
            raise RuntimeError('MCP result missing.')
        return message['result']

    mime = response.headers.get_content_type()
    if mime == 'application/json':
        blob = response.read(MAX_RESPONSE + 1)
        if len(blob) > MAX_RESPONSE:
            raise RuntimeError('MCP response too large.')
        result = parse(blob)
        if result is not None:
            return result
    elif mime == 'text/event-stream':
        data, budget = [], MAX_RESPONSE
        while True:
            line = response.readline(budget + 1)
            budget -= len(line)
            if budget < 0:
                raise RuntimeError('MCP event stream too large.')
            if time.monotonic() > deadline:
                raise TimeoutError('MCP stream timed out.')
            value = line.rstrip(b'\r\n')
            if value.startswith(b'data:'):
                data.append(value[5:].removeprefix(b' '))
            elif not value and data:
                payload = b'\n'.join(data)
                data.clear()
                if payload.strip():
                    result = parse(payload)
                    if result is not None:
                        return result
            if not line:
                break
    raise RuntimeError('No valid MCP response received.')


def validated_text(result, source):
    if result.get('isError', False) is not False:
        raise RuntimeError('humanize_text returned a tool error. Check service limits.')
    item = result.get('structuredContent')
    if not isinstance(item, dict) or item.get('status') != 'completed' or item.get('error'):
        raise RuntimeError('MCP generation did not complete successfully.')
    if item.get('originalText') != source:
        raise RuntimeError('MCP returned a different original input.')
    text = item.get('humanizedText')
    if not nonempty(text):
        raise RuntimeError('MCP returned empty output.')
    return text.strip()


class HumanizeMCP:
    """One negotiated session, independent synchronous HTTP calls, no automatic retries."""
    def __init__(self, timeout):
        self.timeout = timeout
        self.headers = {'Accept': 'application/json, text/event-stream',
                        'Content-Type': 'application/json', 'User-Agent': 'humanrizeai/1.0'}
        info = self.rpc('initialize', {'protocolVersion': PROTOCOL, 'capabilities': {},
                        'clientInfo': {'name': 'humanrizeai', 'version': '1.0'}}, 1)
        if info.get('protocolVersion') != PROTOCOL:
            raise RuntimeError('Unsupported MCP protocol version.')
        self.headers['MCP-Protocol-Version'] = PROTOCOL
        self.rpc('notifications/initialized', {}, None)
        tools = self.rpc('tools/list', {}, 2).get('tools', [])
        if not any(t.get('name') == 'humanize_text' and
                   'text' in t.get('inputSchema', {}).get('properties', {}) for t in tools):
            raise RuntimeError('HumanizeAI MCP does not advertise humanize_text(text).')

    def rpc(self, method, params, call_id):
        body = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if call_id is not None:
            body['id'] = call_id
        req = urllib.request.Request(ENDPOINT, json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                     headers=self.headers)
        deadline = time.monotonic() + self.timeout
        try:
            with urllib.request.build_opener(FixedEndpoint()).open(req, timeout=self.timeout) as response:
                if call_id is None:
                    if response.status != 202:
                        raise RuntimeError('MCP initialization notification not acknowledged.')
                    return
                if method == 'initialize':
                    session = response.headers.get('Mcp-Session-Id')
                    if session:
                        if not re.fullmatch(r'[!-~]+', session):
                            raise RuntimeError('Invalid MCP session ID.')
                        self.headers['Mcp-Session-Id'] = session
                return read_rpc(response, call_id, deadline)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise RuntimeError(f'MCP HTTP {exc.code} during {method}. Check access and limits.') from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise RuntimeError(f'MCP connection failed during {method} ({type(exc).__name__}).') from exc

    def humanize(self, source, call_id):
        result = self.rpc('tools/call', {'name': 'humanize_text', 'arguments': {'text': source}}, call_id)
        return validated_text(result, source)


def doctor(online=False):
    """Network access is opt-in. Never submit text during a check."""
    root = Path(__file__).resolve().parents[1]
    required = ('SKILL.md', 'references/review-and-repair.md')
    missing = [name for name in required if not (root / name).is_file()]
    ready = sys.version_info >= (3, 10) and not missing
    if online and ready:
        HumanizeMCP(20)
    print(json.dumps({
        'skill_root': str(root), 'python': sys.version.split()[0],
        'local_workflow_ready': ready, 'missing_files': missing, 'transport': 'mcp',
        'endpoint': ENDPOINT, 'protocol': PROTOCOL, 'tool': 'humanize_text',
        'service_tested': online and ready,
    }, ensure_ascii=False, indent=2))
    if not ready:
        raise SystemExit(1)


def receipt_path(path, item):
    rid = item.get('request_id')
    if not isinstance(rid, str) or not re.fullmatch('[a-f0-9]{32}', rid):
        raise ValueError('Invalid request identifier.')
    return path.parent / 'mcp' / (rid + '.json')


def fetch(client, destination, source, item):
    # Only this worker writes this request's receipt. The scheduler alone changes job.json.
    text = client.humanize(source, item['request_id'])
    save(destination, {**item, 'output': text, 'output_sha256': digest(text)})


def recover(path, job, key):
    item = job['inflight'][key]
    i = item['index']
    if not 1 <= i <= len(job['chunks']) or key != str(i):
        raise ValueError('Unknown pending batch.')
    c = job['chunks'][i - 1]
    if (item['version'] != len(c['versions']) + 1 or item['input_sha256'] != digest(c['input'])
            or item['attempt'] != c['attempts'] or c['output'] is not None or c['selected'] is not None):
        raise ValueError('Pending MCP request does not match this batch.')
    record = json.loads(receipt_path(path, item).read_text(encoding='utf-8'))
    if (not nonempty(record.get('output')) or digest(record['output']) != record.get('output_sha256')
            or any(record.get(k) != item[k] for k in
                   ('index', 'version', 'input_sha256', 'request_id', 'attempt'))):
        raise ValueError('MCP receipt does not match this request.')
    c['request_id'] = item['request_id']
    accept(path, job, i, record['output'], item['version'])


def run(path, job, timeout, workers=10):
    if not 1 <= workers <= 10:
        raise ValueError('Workers must be between 1 and 10.')
    pending = job['inflight']
    for key, item in list(pending.items()):
        if 'request_id' in item and receipt_path(path, item).is_file():
            recover(path, job, key)
    if job['pending'] is not None or pending:
        raise RuntimeError('Unresolved requests remain. Inspect status before retrying. Nothing was resent.')
    todo = [c for c in open_batches(job) if c['output'] is None]
    if not todo:
        if open_batches(job):
            prepare_quality(path, job)
        else:
            print('All batches selected. Run review-prepare.')
        return
    if any(c['attempts'] >= MAX_REQUEST_ATTEMPTS for c in todo):
        raise ValueError('Request attempt limit reached for this version.')
    (path.parent / 'mcp').mkdir(exist_ok=True)
    client = HumanizeMCP(timeout)
    job.update(workers=workers, last_error=None)
    active, failures = {}, {}
    queue = iter(todo)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            while not failures and len(active) < workers:
                c = next(queue, None)
                if c is None:
                    break
                c['attempts'] += 1
                key = str(c['index'])
                item = {'index': c['index'], 'version': len(c['versions']) + 1,
                        'request_id': uuid.uuid4().hex, 'attempt': c['attempts'],
                        'input_sha256': digest(c['input'])}
                pending[key] = item
                save(path, job)  # Always checkpoint before issuing a request.
                future = pool.submit(fetch, client, receipt_path(path, item), c['input'], item)
                active[future] = key
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                key = active.pop(future)
                try:
                    future.result()
                except Exception as error:
                    failures[key] = str(error) or type(error).__name__
                    pending[key]['error'] = failures[key]
                    save(path, job)
                else:
                    recover(path, job, key)
    if failures:
        raise RuntimeError('MCP requests need attention: ' + json.dumps(failures, ensure_ascii=False))
    prepare_quality(path, job)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('doctor', help='Check local files without a job.')
    p.add_argument('--online', action='store_true', help='Check MCP handshake and tool discovery without sending text.')
    p = commands.add_parser('prepare')
    p.add_argument('--input', required=True)
    p.add_argument('--job', required=True)
    p.add_argument('--limit', type=int, default=200)
    for name in ('run', 'status', 'export', 'accept', 'retry', 'quality-prepare', 'quality-apply',
                 'review-prepare', 'review-apply', 'review-complete'):
        p = commands.add_parser(name)
        p.add_argument('--job', required=True)
        if name == 'run':
            p.add_argument('--timeout', type=int, default=120)
            p.add_argument('--workers', type=int, default=10)
        if name == 'retry':
            p.add_argument('--confirmed-no-result', action='store_true', required=True)
        if name == 'export':
            p.add_argument('--output', required=True)
        if name in ('accept', 'retry'):
            p.add_argument('--index', type=int, required=True)
            p.add_argument('--version', type=int, required=True)
        if name == 'accept':
            p.add_argument('--text-file', required=True)
        if name in ('quality-apply', 'review-apply'):
            p.add_argument('--report', required=True)
        if name == 'review-complete':
            p.add_argument('--confirmed-sha256', required=True)
            p.add_argument('--note', required=True)
    args = parser.parse_args()
    if args.command == 'doctor':
        doctor(args.online)
        return
    if args.command == 'prepare':
        text = Path(args.input).read_text(encoding='utf-8-sig')
        if not text.strip():
            raise ValueError('Source text is empty.')
        prefix, chunks = split_text(text, args.limit)
        path = Path(args.job).resolve() / 'job.json'
        if path.exists():
            raise ValueError('Job already exists. Resume it or choose a new directory.')
        path.parent.mkdir(parents=True, exist_ok=True)
        job = {'version': 3, 'source_sha256': digest(text), 'source_path': str(Path(args.input).resolve()),
               'limit': args.limit, 'prefix': prefix, 'chunks': chunks,
               'transport': 'mcp', 'pending': None, 'last_error': None, 'review': None}
        save(path, job)
        print(f'Prepared {len(chunks)} batches, at most {args.limit} units each. Job: {path}')
        return
    path, job = load(args.job)
    if args.command not in ('run', 'status') and (path.parent / 'run.lock').exists():
        raise ValueError('A runner owns this job. Wait for it to exit before changing task records.')
    if args.command == 'run':
        if args.timeout < 1:
            raise ValueError('Timeout must be positive.')
        lock = path.parent / 'run.lock'
        try:
            with lock.open('x', encoding='utf-8') as stream:
                stream.write(str(os.getpid()))
        except FileExistsError:
            raise ValueError('Job is already locked. Inspect its runner before removing a stale run.lock.')
        try:
            path, job = load(args.job)
            run(path, job, args.timeout, args.workers)
        except (Exception, KeyboardInterrupt) as error:
            job['last_error'] = str(error) or 'Interrupted.'
            save(path, job)
            raise RuntimeError(job['last_error']) from error
        finally:
            lock.unlink(missing_ok=True)
    elif args.command == 'status':
        phase = 'mcp_processing'
        todo = open_batches(job)
        if todo and all(c['output'] is not None for c in todo) and not job['pending'] and not job['inflight']:
            phase = 'quality_required'
        if not todo:
            phase = 'review_required'
            if job['review'] is not None:
                try:
                    checked_review(path, job)
                    phase = 'review_blocked' if job['review']['unresolved'] else 'final_reread_required'
                    if job['review']['status'] == 'verified':
                        final = checked_review(path, job, require_verified=True)
                        phase = 'ready_to_export'
                        exported = job['review'].get('export_path')
                        if exported and Path(exported).is_file() and read_text_exact(exported) == final:
                            phase = 'complete'
                except (ValueError, OSError, KeyError):
                    phase = 'review_invalid'
        received = [len(c['versions']) + int(c['selected'] is None and c['output'] is not None)
                    for c in job['chunks']]
        print(json.dumps({'completed': len(job['chunks']) - len(todo),
                          'round': len(todo[0]['versions']) + 1 if todo else None,
                          'waiting_for_mcp': [c['index'] for c in todo if c['output'] is None],
                          'waiting_for_grade': [c['index'] for c in todo if c['output'] is not None],
                          'versions_received': sum(received),
                          'max_versions': round_limit(job),
                          'received_by_round': [sum(n >= r for n in received) for r in range(1, round_limit(job) + 1)],
                          'selected_versions': {c['index']: c['selected'] for c in job['chunks'] if c['selected']},
                          'compared_batches': [c['index'] for c in job['chunks'] if c['comparison']],
                          'single_word_repairs': [c['index'] for c in job['chunks'] if c['selected']
                                                  and c['versions'][c['selected'] - 1].get('single_fix')],
                          'total': len(job['chunks']), 'pending': job['pending'],
                          'inflight': job['inflight'], 'workers': job.get('workers', 10),
                          'phase': phase, 'workflow_complete': phase == 'complete', 'review': job['review'],
                          'last_error': job['last_error'], 'transport': 'mcp', 'endpoint': ENDPOINT}, ensure_ascii=False, indent=2))
    elif args.command == 'quality-prepare':
        prepare_quality(path, job)
    elif args.command == 'quality-apply':
        apply_quality(path, job, args.report)
    elif args.command == 'review-prepare':
        prepare_review(path, job)
    elif args.command == 'review-apply':
        record_review(path, job, args.report)
    elif args.command == 'review-complete':
        finish_review(path, job, args.confirmed_sha256, args.note)
    elif args.command == 'accept':
        old = job['pending'] or job['inflight'].get(str(args.index))
        if job.get('transport') == 'mcp' or not old or 'request_id' in old:
            raise ValueError('Manual import is only for a verified pending legacy result.')
        accept(path, job, args.index, Path(args.text_file).read_text(encoding='utf-8-sig'), args.version)
    elif args.command == 'retry':
        if not 1 <= args.index <= len(job['chunks']):
            raise ValueError('Invalid batch index.')
        legacy = job['pending'] is not None and job['pending']['index'] == args.index
        if not legacy and str(args.index) not in job['inflight']:
            raise ValueError('No matching pending batch.')
        c = job['chunks'][args.index - 1]
        pending = job['pending'] if legacy else job['inflight'][str(args.index)]
        if 'request_id' in pending and receipt_path(path, pending).exists():
            raise ValueError('MCP receipt exists. Use run to recover it.')
        if (pending['index'] != args.index or args.version != len(c['versions']) + 1 or pending.get('version', 1) != args.version
                or c['output'] is not None or c['selected'] is not None):
            raise ValueError('Retry does not match the pending version.')
        if c['attempts'] >= MAX_REQUEST_ATTEMPTS:
            raise ValueError('Two-submission limit reached for this version.')
        if legacy:
            job['pending'] = None
        job['inflight'].pop(str(args.index), None)
        save(path, job)
        print('Pending flag cleared. Use run when ready to retry the same version.')
    elif args.command == 'export':
        final = checked_review(path, job, require_verified=True)
        output = Path(args.output).resolve()
        if output == Path(job['source_path']).resolve():
            raise ValueError('Refusing to overwrite source.')
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('x', encoding='utf-8', newline='') as stream:
            stream.write(final)
        job['review']['export_path'] = str(output)
        save(path, job)
        print('Exported: ' + str(output))


if __name__ == '__main__':
    # The host can pipe the CLI through a console with a non-UTF-8 locale.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print('STOPPED: ' + (str(error) or 'Interrupted.'), file=sys.stderr)
        sys.exit(2)
