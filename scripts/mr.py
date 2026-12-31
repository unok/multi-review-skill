#!/usr/bin/env python3
"""Mechanical operations for multi-review. Decisions stay with the caller."""
import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import fcntl
from fractions import Fraction
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tokenize

SKILL = Path(__file__).resolve().parents[1]
TREE_ID = r'(?:[0-9a-f]{40}|[0-9a-f]{64})'
MAX_OPTIONAL_SPECIALISTS = 4
DEFAULT_SPECIALISTS = ('pattern-consistency', 'naming-symmetry')
MAX_SPECIALISTS = len(DEFAULT_SPECIALISTS) + MAX_OPTIONAL_SPECIALISTS
MAX_ITERATIONS = 5
MAX_CONFIRM_REVIEWS = 2
CONFIRM_SPECIALISTS = ('bug-hunt', 'test-quality')
CONFIRM_DECISIONS_HEADING = '異議を出してよい方針'
CONFIRM_DECISIONS_DESCRIPTION = (
    'この方針は呼び出し元が選別で決めたもので、前回までの実行から引き継いだものを含むことがある。'
    '誤っている可能性がある。具体的な不備を示せるなら決定 ID を書いて指摘してよい。')
REJECTED_PROMPT_CONDITION = (
    '（同じ内容は再報告不要。却下の理由が誤っている具体例を示せる場合だけ、'
    '「問題:」欄に指摘 ID と具体例（入力・手順・結果）を書いて再指摘してよい）:')
CONFIRM_REJECTED_HEADING = '却下済み' + REJECTED_PROMPT_CONDITION
CARRIED_HELD_HEADING = '前回までの実行で保留済み（検討済みのため再報告不要）:'
CARRIED_REJECTED_HEADING = '前回までの実行で却下済み' + REJECTED_PROMPT_CONDITION
INVENTORY_MAX_BYTES = 32768
INVENTORY_VALUE_CHARS = 120
INVENTORY_SIGNATURE_CHARS = 240
INVENTORY_LOCATION_LINES = 24
ASCII_CONTROL_END = 0x20
ASCII_DELETE = 0x7F
# 見出しだけで枠を使い切らず、3分類のうち1分類分は項目に残す。
INVENTORY_HEADER_SHARE = Fraction(2, 3)
INVENTORY_FILE = 'inventory.md'
INVENTORY_JSON_FILE = 'inventory.json'
INVENTORY_METHODS = {'Python': 'ast', 'TypeScript': 'TypeScript compiler API',
                     'Go': 'go/parser + go/ast'}
INVENTORY_LANGUAGES = {'.py': 'Python', '.go': 'Go',
                       **dict.fromkeys(('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'), 'TypeScript')}
DIFF_BUDGET = 200000
REVIEW_TIMEOUT = 600
GUARD_TIMEOUT = 600
INVENTORY_MAX_EXPONENT = 10000
INVENTORY_TIMEOUT = 30
JA_TIMEOUT = 1800
JA_BATCH_LIMIT = 100000
NEAR_FIX_LINES = 5
STDERR_TAIL_CHARS = 4000
MAX_ATTEMPTS = 2
# Two general + six specialist jobs; ja batches may wait in the queue.
MAX_PARALLEL = 8
KILL_WAIT_SECONDS = 1
EXIT_AWAITING = 2
EXIT_CANDIDATES = 10
LEDGER_FILE = 'findings.json'
RUN_FILE = 'run.json'
FIXDIFF_FILE = 'fixdiff.json'
FIX_DIFF_FILE = 'fix.diff'
SNAPSHOT_MODE_FILE = 'snapshot.mode'
# mr snapshot がイテレーションディレクトリに作る成果物。snapshot/ は複製モードの写しのディレクトリ。
SNAPSHOT_ARTIFACTS = ('snapshot.index', 'snapshot.tree', 'snapshot', 'snapshot.files', 'snapshot.json',
                      SNAPSHOT_MODE_FILE)
LEDGER_MD_FILE = 'ledger.md'
DECISIONS_FILE = 'decisions.json'
DECISIONS_MD_FILE = 'decisions.md'
# 対象ルートの作業ツリー側のディレクトリ。レポートファイル・常設の決定事項・写しを置く。
MULTI_REVIEW_DIR = '.multi-review'
# mr archive が MULTI_REVIEW_DIR/<タイムスタンプ>/ に書く、実行の要約。
CARRY_META_FILE = 'carry-meta.json'
CARRY_META_VERSION = 1
# mr init --carry-from が写しから取り込んだ前回の却下・保留。台帳とは別に R 直下に置く。
CARRIED_FILE = 'carried.json'
CARRIED_VERSION = 1
CARRIED_STATES = ('rejected', 'on_hold')
CARRIED_PROMPT_MAX_BYTES = 8192
CARRY_MAX_GENERATIONS = 3
CARRIED_FIELDS = ('id', 'reviewId', 'originalId', 'status', 'file', 'line', 'problem', 'reason',
                  'severity', 'source', 'generation', 'changed')
DECISIONS_MAX_BYTES = 8192
DECISION_TYPES = {'policy': '方針', 'triage': '再報告しない基準'}
DECISION_SOURCES = {'user': '利用者共通', 'project': 'プロジェクト', 'carried': '前回の実行'}
STATUS_AWAITING = 'awaiting_instruction'
NO_LINE_MARK = '［行なし］'
NO_VALUE_MARK = '［初期値なし］'
FILE_HEADER = '=== FILE: '
# Exclusion rules copied from ja-review/SKILL.md, 2026-11-10 (see JOB_MODELS).
JA_EXCLUDED_DIRS = ('dist', 'build')
JA_EXCLUDED_FILES = ('pnpm-lock.yaml', 'package-lock.json', 'npm-shrinkwrap.json', 'yarn.lock', 'bun.lockb')
JA_TEXT = re.compile(r'[\u3040-\u30ff\u4e00-\u9fff]')
SPAN_SEPARATOR = ', '
REVIEWERS = ('claude', 'codex', 'agy', 'ja-review')
REVIEWER_SELECTION_VERSION = 1
SEVERITIES = {'high': '高', 'medium': '中', 'low': '低'}
NEXT = {name: name for name in ('finish', 'limit', 'rereview', 'abort', 'caller_decision', 'awaiting_instruction')}
INVALIDATE_BEFORE_LOAD = {'inventory'}
DOWNSTREAM = {'inventory': (INVENTORY_FILE, INVENTORY_JSON_FILE),
              'prompts': ('prompts.json', 'review.json', 'collected.json', 'collected.md',
                          'target.diff', 'target.json', 'ja-review'),
              'review': ('review.json', 'collected.json', 'collected.md'),
              'collect': ('collected.json', 'collected.md')}
# jev-guard treats section risk at or above this probability as new risk.
SECTION_RISK_THRESHOLD = .5
# jev-guard rereview はこの確信度未満の判定を low_confidence にする。
GATE_MIN_CONFIDENCE = .2
DIFF_OPTIONS = ('--no-ext-diff', '--no-textconv', '--no-color',
                '--src-prefix=a/', '--dst-prefix=b/')
DIFF_HUNK = re.compile(r'@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*')
JOB_MODELS = {
    'default': {'claude': {'general': ('claude-opus-5-5', 'medium'),
                           'specialist': ('claude-opus-5-5', 'high')},
                'codex': {'general': ('gpt-6.3-astra', 'medium')},
                'agy': {'general': ('gemini-4-neon-medium', None)}},
    'codex': {'claude': {'general': ('claude-opus-5-5', 'high')},
              'codex': {'general': ('gpt-6.3-astra', 'medium'),
                        'specialist': ('gpt-6.3-astra', 'high')},
              'agy': {'general': ('gemini-4-neon-medium', None)}},
    # Model copied from ~/.claude/skills/ja-review/SKILL.md, 2026-11-10.
    'ja-review': {'agy': {'general': ('gemini-4-neon-medium', None)}},
}
# 利用者の決定により、代役は総合・専門役割とも同じモデルと effort に固定し、プロファイルの claude の指定に合わせない。
SUBSTITUTE_CLI = 'claude'
SUBSTITUTE_MODEL = ('claude-opus-5-6', 'medium')
USAGE_LIMIT_ERROR = re.compile(r"ERROR: You['’]ve hit your usage limit\b")
USAGE_LIMIT_REASON = 'usage limit'
RULES_STATUSES = {name: name for name in ('clear', 'candidates', 'error', 'not_performed')}
STATES = ('unresolved', 'fixed', 'on_hold', 'rejected')
LABELS = ('未解決', '修正済み', '保留', '却下')
FIELDS = {'id', 'severity', 'source', 'file', 'line', 'problem', 'fixSummary',
          'fixedIteration', 'status', 'reason'}


class Failure(Exception):
    pass


EXPECTED_ERRORS = (Failure, OSError, ValueError, subprocess.TimeoutExpired)
INVENTORY_PARSE_ERRORS = (*EXPECTED_ERRORS, SyntaxError, RecursionError)


def require(condition, message):
    if not condition:
        raise Failure(message)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def positive_int(value):
    return type(value) is int and value > 0


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON key: ' + key)
        result[key] = value
    return result


def parse_json(text):
    return json.loads(text, object_pairs_hook=unique_object,
                      parse_constant=lambda value: require(False, 'invalid JSON number: ' + value))


def read_json(path):
    return parse_json(path.read_text(encoding='utf-8'))


def load_run(root):
    run = read_json(root / RUN_FILE)
    require(isinstance(run, dict) and
            all(nonempty(run.get(key)) for key in ('cwd', 'jaSkill', 'baseSummary')) and
            run.get('mode') in ('paths', 'uncommitted', 'base') and
            run.get('profile') in ('default', 'codex') and
            all(type(run.get(key)) is bool for key in ('git', 'jaReview')) and
            all(isinstance(run.get(key), list) and all(nonempty(v) for v in run[key])
                for key in ('paths', 'roles', 'excluded')) and
            set(run['excluded']) <= set(REVIEWERS) and
            positive_int(run.get('diffBudget')) and
            all(type(run.get(key)) in (int, float) and run[key] > 0 and math.isfinite(run[key])
                for key in ('timeout', 'jaTimeout')) and
            type(run.get('taskSequence')) is int and run['taskSequence'] >= 0 and
            isinstance(run.get('tasks'), dict) and
            (run.get('base') is None or nonempty(run['base'])) and
            (run['mode'] != 'base' or nonempty(run.get('base'))), 'invalid run state')
    require(all(nonempty(name) and isinstance(entry, dict) and positive_int(entry.get('sequence')) and
                'hash' in entry and (entry['hash'] is None or nonempty(entry['hash']))
                for name, entry in run['tasks'].items()) and
            isinstance(run.get('imports', {}), dict) and
            all(nonempty(k) and nonempty(v) for k, v in run.get('imports', {}).items()),
            'invalid run state')
    role_list(','.join(run['roles']))
    # 旧版が作った run.json にはこのキーがないため、版 0（従来のレビュアー構成）として扱う。
    selection_version = run.get('reviewerSelectionVersion', 0)
    require(type(selection_version) is int and selection_version in (0, REVIEWER_SELECTION_VERSION),
            'invalid run state')
    # 旧版が作った run.json にはこのキーがないため、空配列として扱う。
    confirms = run.get('confirmIterations', [])
    require(isinstance(confirms, list) and len(confirms) <= MAX_CONFIRM_REVIEWS and
            all(positive_int(i) and i <= MAX_ITERATIONS for i in confirms) and
            confirms == sorted(set(confirms)), 'invalid run state')
    require(type(run.get('decisionSequence', 0)) is int and run.get('decisionSequence', 0) >= 0 and
            isinstance(run.get('decisionImports', {}), dict) and
            all(nonempty(k) and isinstance(v, str) and re.fullmatch(r'D[1-9]\d*', v)
                for k, v in run.get('decisionImports', {}).items()), 'invalid run state')
    # 旧版が作った run.json には branch がないため、キーの有無はそのままにする。
    require(run.get('branch') is None or nonempty(run['branch']), 'invalid run state')
    return run


def prompt_confirm(state):
    # 旧版が作った prompts.json にはこのキーがないため、false として扱う。
    confirm = state.get('confirm', False)
    require(type(confirm) is bool, 'invalid prompts.json confirm')
    return confirm


def load_review_state(directory, filename):
    state = read_json(directory / filename)
    require(isinstance(state, dict) and isinstance(state.get('reviewers'), list),
            'invalid ' + filename)
    if filename == 'prompts.json':
        require(nonempty(state.get('cwd')) and positive_int(state.get('iteration')), 'invalid prompts.json')
        prompt_confirm(state)
    for job in state['reviewers']:
        require(isinstance(job, dict) and
                all(nonempty(job.get(key)) for key in ('cli', 'source', 'model', 'prompt', 'output')) and
                (not is_ja_review(job) or job['cli'] == 'agy') and
                (nonempty(job.get('effort')) or job['cli'] == 'agy' and job.get('effort') is None) and
                type(job.get('timeout')) in (int, float) and job['timeout'] > 0 and math.isfinite(job['timeout']),
                'invalid ' + filename + ' reviewer')
        if filename == 'review.json':
            require(job.get('status') in ('success', 'absent') and
                    (job['status'] != 'success' or job['cli'] in REVIEW_CLIS), 'invalid review.json reviewer')
    return state


def write_atomic(path, data, *, exclusive=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = data.encode('utf-8') if isinstance(data, str) else data
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            name = stream.name
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # 書き終えた内容を、既にファイルがあれば FileExistsError で失敗する形で置く。
            os.link(name, path)
        else:
            os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def save_json(path, value):
    write_atomic(path, json.dumps(value, indent=2) + '\n')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run_command(argv, cwd, *, data=None, env=None, allowed=(0,), timeout=None):
    if timeout is None:
        result = subprocess.run(argv, cwd=cwd, input=data, capture_output=True, env=env)
    else:
        result = completed_process(argv, timeout, *run_process_group(argv, cwd, data, timeout, env=env))
    require(result.returncode in allowed,
            f'{argv[0]} exited {result.returncode}: ' + result.stderr.decode('utf-8', 'replace'))
    return result


def completed_process(argv, timeout, code, stdout, stderr, reason):
    if reason == 'timeout':
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr)
    require(reason is None, reason)
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


def git(cwd, *args, **kwargs):
    return run_command(['git', *args], cwd, **kwargs).stdout


def plain_diff(cwd, subcommand, *args, paths=()):
    pathspec = ['--', *paths] if paths else []
    return git(cwd, '--literal-pathspecs', '-c', 'core.quotePath=true', '-c', 'diff.suppressBlankEmpty=false',
               subcommand, *DIFF_OPTIONS, *args, *pathspec)


def validate_ledger(value):
    require(isinstance(value, dict) and set(value) == {'reviewId', 'iteration', 'findings'},
            'invalid ledger fields')
    require(nonempty(value['reviewId']) and positive_int(value['iteration']), 'invalid ledger identity')
    require(isinstance(value['findings'], list), 'findings must be an array')
    seen = set()
    for item in value['findings']:
        require(isinstance(item, dict) and set(item) <= FIELDS, 'unknown finding fields')
        require({'id', 'severity', 'source', 'file', 'line', 'problem', 'status'} <= set(item),
                'missing finding fields')
        require(all(nonempty(item[key]) for key in ('id', 'source', 'file', 'problem')),
                'empty finding string')
        require(item['id'] not in seen, 'duplicate finding ID')
        seen.add(item['id'])
        require(item['severity'] in SEVERITIES.values() and item['status'] in STATES,
                'invalid severity or status')
        require(positive_int(item['line']), 'line must be a positive integer')
        for key in ('reason', 'fixSummary'):
            require(key not in item or isinstance(item[key], str), 'invalid ' + key)
        if 'fixedIteration' in item:
            require(item['status'] == 'fixed' and positive_int(item['fixedIteration']) and
                    item['fixedIteration'] <= value['iteration'], 'invalid fixedIteration')
        if item['status'] in ('rejected', 'on_hold'):
            require(nonempty(item.get('reason')), 'rejection/hold reason required')
        else:
            require('reason' not in item, 'reason is only for rejected/on_hold')
        if item['status'] == 'fixed':
            require(nonempty(item.get('fixSummary')) and 'fixedIteration' in item,
                    'fixed finding needs summary and iteration')
    return value


def load_ledger(root):
    return validate_ledger(read_json(root / LEDGER_FILE))


def natural_id_key(text):
    # 受領ハッシュを安定させるには、F1/F01 の同順位も文字列で決着させる必要がある。
    return (tuple((1, int(p)) if p.isdecimal() else (0, p)
                  for p in re.split(r'(\d+)', text)), text)


def render(root, ledger):
    output = root / LEDGER_MD_FILE
    if shutil.which('jev-guard'):
        temporary = root / 'ledger.render.md'
        temporary.unlink(missing_ok=True)
        run_command(['jev-guard', 'ledger', 'render', '--findings', str(root / LEDGER_FILE),
                     '--out', str(temporary)], root, timeout=GUARD_TIMEOUT)
        require(temporary.is_file(), 'ledger render produced no output')
        os.replace(temporary, output)
    else:
        sections = []
        for state, label in zip(STATES, LABELS):
            items = sorted((i for i in ledger['findings'] if i['status'] == state),
                           key=lambda i: natural_id_key(i['id']))
            rows = []
            for item in items:
                fields = [('ID', item['id']), ('重要度', item['severity']),
                          ('出所', item['source']), ('ファイル', f"{display_path(item['file'])}:{item['line']}"),
                          ('問題', item['problem'])]
                if 'reason' in item:
                    fields.append(('理由', item['reason']))
                if item['status'] == 'fixed':
                    fields.append(('修正イテレーション', str(item['fixedIteration'])))
                rows.append('- ' + ' | '.join(key + ': ' + re.sub(
                    r'\s*(?:\r\n|[\r\n\u2028\u2029])\s*', ' ', value)
                    for key, value in fields))
            sections.append('## ' + label + '\n\n' + '\n'.join(rows or ['なし']))
        write_atomic(output, '\n\n'.join([
            '# 台帳', '<!-- jev-guard ledger render で生成。編集は findings.json に対して行う -->',
            *sections]) + '\n')


def normalize_finding(item):
    require('line' in item and nonempty(item.get('problem')), 'line and problem required')
    item = dict(item)
    if item.get('line') in (None, '-'):
        # jev-guard's ledger schema requires a positive integer, so null cannot be stored.
        item['line'] = 1
        if not item.get('problem', '').startswith(NO_LINE_MARK):
            item['problem'] = NO_LINE_MARK + item.get('problem', '')
    return item


def add_findings(source, ledger, run):
    ids = []
    incoming = read_json(source)
    incoming = incoming if isinstance(incoming, list) else [incoming]
    for raw in incoming:
        require(isinstance(raw, dict), 'finding must be an object')
        item = normalize_finding(raw)
        item.setdefault('status', 'unresolved')
        receipt = str(ledger['iteration']) + ':' + digest(
            json.dumps(item, sort_keys=True).encode())
        previous_id = run.get('imports', {}).get(receipt)
        if 'id' not in item and previous_id:
            require(any(i['id'] == previous_id for i in ledger['findings']), 'import receipt without finding')
            ids.append(previous_id)
            continue
        if 'id' not in item:
            numbers = [int(i['id'][1:]) for i in ledger['findings']
                       if re.fullmatch(r'F\d+', i['id'])]
            item['id'] = 'F' + str(max(numbers, default=0) + 1)
        ledger['findings'].append(item)
        if 'id' not in raw:
            run.setdefault('imports', {})[receipt] = item['id']
        ids.append(item['id'])
    return ids


def change_findings(args, ledger):
    action, ids = args.action, []
    require(args.ids, 'finding IDs required')
    require(set(args.ids) <= {i['id'] for i in ledger['findings']}, 'unknown finding ID')
    if action == 'update':
        patch = read_json(args.input)
        require(isinstance(patch, dict) and set(patch) <=
                {'severity', 'source', 'file', 'line', 'problem'}, 'invalid update fields')
        if 'line' in patch:
            require(patch['line'] in (None, '-') or positive_int(patch['line']),
                    'line must be a positive integer, null or "-"')
    for item in ledger['findings']:
        if item['id'] not in args.ids:
            continue
        ids.append(item['id'])
        if action == 'update':
            unknown_line = item['line'] == 1 and item['problem'].startswith(NO_LINE_MARK)
            item.update(patch)
            if positive_int(patch.get('line')):
                item['problem'] = item['problem'].removeprefix(NO_LINE_MARK)
            elif unknown_line:
                item['line'] = None
            item.update(normalize_finding(item))
            continue
        if action == 'fix':
            require(nonempty(args.summary), 'fix summary required')
            require(args.iteration == ledger['iteration'], 'fix iteration must be current')
            item.update(status='fixed', fixSummary=args.summary, fixedIteration=args.iteration)
            item.pop('reason', None)
        else:
            require(nonempty(args.reason), 'reason required')
            item.update(status='rejected' if action == 'reject' else 'on_hold', reason=args.reason)
            item.pop('fixedIteration', None)
            item.pop('fixSummary', None)
    return ids


def save_ledger_and_run(root, ledger, run):
    original = (root / LEDGER_FILE).read_bytes()
    save_json(root / LEDGER_FILE, validate_ledger(ledger))
    try:
        save_json(root / RUN_FILE, run)
    except BaseException:
        write_atomic(root / LEDGER_FILE, original)
        raise


def ledger_action(args, root, run):
    ledger = load_ledger(root)
    ids = []
    if args.action in ('add', 'update'):
        require(args.input is not None, '--input required for ' + args.action)
    if args.action == 'add':
        ids = add_findings(args.input, ledger, run)
    elif args.action != 'render':
        ids = change_findings(args, ledger)
    validate_ledger(ledger)
    if args.action != 'render':
        save_ledger_and_run(root, ledger, run)
    render(root, ledger)
    return {'ids': ids}


def validate_decisions(value, ledger, run):
    require(isinstance(value, dict) and set(value) == {'reviewId', 'decisions'} and
            value['reviewId'] == ledger['reviewId'] and isinstance(value['decisions'], list),
            'invalid decisions fields or identity')
    seen = set()
    finding_ids = {item['id'] for item in ledger['findings']}
    for item in value['decisions']:
        require(isinstance(item, dict) and
                {'id', 'type', 'body', 'reason', 'iteration'} <= set(item) <=
                {'id', 'type', 'body', 'reason', 'iteration', 'findingIds', 'sources'}, 'invalid decision fields')
        if 'sources' in item:
            sources = item['sources']
            require(isinstance(sources, list) and sources and
                    all(isinstance(source, str) and source in DECISION_SOURCES for source in sources) and
                    sources == [source for source in DECISION_SOURCES if source in sources],
                    'invalid decision sources')
        require(nonempty(item['id']) and re.fullmatch(r'D[1-9]\d*', item['id']) and
                item['id'] not in seen, 'invalid or duplicate decision ID')
        seen.add(item['id'])
        require(nonempty(item['type']) and item['type'] in DECISION_TYPES and
                all(nonempty(item[key]) for key in ('body', 'reason')), 'invalid decision strings')
        require(positive_int(item['iteration']) and item['iteration'] <= ledger['iteration'],
                'invalid decision iteration')
        links = item.get('findingIds', [])
        require(isinstance(links, list) and all(nonempty(link) for link in links) and
                len(set(links)) == len(links) and set(links) <= finding_ids, 'invalid decision findingIds')
        require(int(item['id'][1:]) <= run.get('decisionSequence', 0), 'invalid decision sequence')
    require(set(run.get('decisionImports', {}).values()) <= seen, 'import receipt without decision')
    return value


def load_decisions(root, ledger, run):
    path = root / DECISIONS_FILE
    # この成果物は R に属し、リンクをたどると R の外から決定事項を読むことになる。
    require(not path.is_symlink(), 'decisions file must not be a link')
    value = read_json(path) if path.exists() else {'reviewId': ledger['reviewId'], 'decisions': []}
    return validate_decisions(value, ledger, run)


def load_decisions_reported(root, ledger, run):
    try:
        return load_decisions(root, ledger, run)
    except EXPECTED_ERRORS as error:
        raise Failure(display_path(str(root / DECISIONS_FILE)) + ': ' + str(error)) from error


def decisions_markdown(value, iteration=None, field=None, reconsider=(), *, challenge=False, rejected=()):
    sections = []
    for kind, label in DECISION_TYPES.items():
        if kind == 'triage' and iteration == 1:
            continue
        rows = []
        for item in sorted(value['decisions'], key=lambda i: int(i['id'][1:])):
            if challenge and (kind != 'policy' or
                    not ('carried' in item.get('sources', []) or
                         any(i in rejected for i in item.get('findingIds', [])))):
                continue
            if item['type'] != kind or (kind == 'triage' and
                                        set(item.get('findingIds', [])) & set(reconsider)):
                continue
            metadata = f"記録: iter-{item['iteration']}"
            if item.get('sources'):
                metadata += '、出所: ' + '・'.join(DECISION_SOURCES[s] for s in item['sources'])
            if item.get('findingIds'):
                metadata += '、関連: ' + ', '.join(item['findingIds'])
            body = item['body'].replace('\n', '\n  ')
            reason = item['reason'].replace('\n', '\n  ')
            rows.append(f"- {item['id']}（{metadata}）{body}\n  理由: {reason}")
        if rows:
            sections.append('### ' + label + f'（{kind}）\n' + '\n'.join(rows))
            if challenge:
                return '\n\n'.join(['## ' + CONFIRM_DECISIONS_HEADING,
                    CONFIRM_DECISIONS_DESCRIPTION, '\n'.join(rows)]) + '\n'
    if not sections:
        return ''
    if field is not None:
        sections.append('決定事項に反する指摘、基準に当たる指摘は出さない。ただし、決定の前提が崩れている具体例'
                        f'（入力・手順・結果）を示せる場合は、その具体例と決定 ID を「{field}:」に書いて出してよい。')
    return '\n\n'.join(['## 決定事項', *sections]) + '\n'


def bounded_decisions_markdown(value, iteration=None, field='問題', reconsider=(), *, confirm=False, rejected=()):
    full = decisions_markdown(value, field=field)
    ordinary = dict(value, decisions=[item for item in value['decisions']
                                      if 'carried' not in item.get('sources', [])])
    initial = '\n'.join(filter(None, (decisions_markdown(ordinary, 1, field),
                                      decisions_markdown(value, 1, challenge=True))))
    if iteration == 1 and not confirm:
        text = initial
    else:
        text = decisions_markdown(value, iteration, field if iteration is not None else None, reconsider,
                                  challenge=confirm, rejected=rejected)
    # 保存時も全決定と通常の初回の2節を検査し、プロンプト生成時は実際に載せる節も検査する。
    size = max(len(section.encode('utf-8')) for section in (full, initial, text))
    require(size <= DECISIONS_MAX_BYTES,
            f'decisions section is {size} bytes (limit {DECISIONS_MAX_BYTES}); '
            'merge or reduce decisions in decisions.json')
    return text


def save_decisions_and_run(root, value, run):
    path = root / DECISIONS_FILE
    original = path.read_bytes() if path.exists() else None
    save_json(path, value)
    try:
        save_json(root / RUN_FILE, run)
    except BaseException:
        if original is None:
            path.unlink()
        else:
            write_atomic(path, original)
        raise


def add_decision(raw, value, ledger, run, source=None):
    allowed = {'type', 'body', 'reason'} | ({'findingIds'} if source is None else set())
    require(isinstance(raw, dict) and {'type', 'body', 'reason'} <= set(raw) <= allowed,
            'invalid decision input fields')
    item = dict(raw)
    require(nonempty(item['type']) and item['type'] in DECISION_TYPES and
            all(nonempty(item[key]) for key in ('body', 'reason')), 'invalid decision strings')
    links = item.get('findingIds', [])
    require(isinstance(links, list) and all(nonempty(link) for link in links) and
            set(links) <= {i['id'] for i in ledger['findings']}, 'invalid decision findingIds')
    item['findingIds'] = sorted(set(links), key=natural_id_key)
    receipt = digest(json.dumps(item, sort_keys=True).encode())
    previous_id = run.get('decisionImports', {}).get(receipt)
    if previous_id:
        if source:
            previous = next(i for i in value['decisions'] if i['id'] == previous_id)
            previous['sources'] = [s for s in DECISION_SOURCES
                                   if s in {*previous.get('sources', []), source}]
        return previous_id
    run['decisionSequence'] = run.get('decisionSequence', 0) + 1
    item.update(id='D' + str(run['decisionSequence']), iteration=ledger['iteration'])
    if source:
        item['sources'] = [source]
    value['decisions'].append(item)
    run.setdefault('decisionImports', {})[receipt] = item['id']
    return item['id']


def xdg_home(variable, fallback):
    path = Path(os.environ.get(variable) or '')
    if path.is_absolute():
        return path
    # Python 3.12+ の Path.home() は空の HOME で / を返すため、先に除外する。
    if os.environ.get('HOME') == '':
        return None
    try:
        home = Path.home()
    except RuntimeError:
        return None
    return home / fallback if home.is_absolute() else None


def import_decisions(entries, path, value, ledger, run, source):
    ids = set()
    for index, raw in entries:
        try:
            ids.add(add_decision(raw, value, ledger, run, source))
        except EXPECTED_ERRORS as error:
            raise Failure(display_path(str(path)) + f'[{index}]: ' + str(error)) from error
    return ids


def standing_decisions(cwd, value, ledger, run, disabled):
    result = {'count': 0, 'sources': []}
    if disabled:
        return result
    config = xdg_home('XDG_CONFIG_HOME', '.config')
    paths = (config / 'multi-review' / DECISIONS_FILE if config else None,
             cwd / MULTI_REVIEW_DIR / DECISIONS_FILE)
    for source, path in zip(DECISION_SOURCES, paths):
        if path is None or (not path.exists() and not path.is_symlink()):
            continue
        try:
            incoming = read_json(path)
        except EXPECTED_ERRORS as error:
            raise Failure(display_path(str(path)) + ': ' + str(error)) from error
        ids = import_decisions(enumerate(incoming if isinstance(incoming, list) else [incoming]),
                               path, value, ledger, run, source)
        result['sources'].append({'source': source, 'path': str(path),
                                  'ids': sorted(ids, key=lambda item: int(item[1:]))})
    result['count'] = len({item for source in result['sources'] for item in source['ids']})
    return result


def decisions_action(args, root, run):
    ledger = load_ledger(root)
    value = load_decisions_reported(root, ledger, run)
    ids = []
    require(not args.ids or args.action == 'remove', 'IDs are only for remove')
    require(args.input is None or args.action == 'add', '--input is only for add')
    if args.action == 'add':
        require(args.input is not None, '--input required for add')
        incoming = read_json(args.input)
        incoming = incoming if isinstance(incoming, list) else [incoming]
        ids = [add_decision(raw, value, ledger, run) for raw in incoming]
    elif args.action == 'remove':
        require(args.ids, 'decision IDs required')
        require(set(args.ids) <= {i['id'] for i in value['decisions']}, 'unknown decision ID')
        ids = [i['id'] for i in value['decisions'] if i['id'] in args.ids]
        value['decisions'] = [i for i in value['decisions'] if i['id'] not in args.ids]
        run['decisionImports'] = {k: v for k, v in run.get('decisionImports', {}).items() if v not in args.ids}
    validate_decisions(value, ledger, run)
    text = bounded_decisions_markdown(value) or '決定事項なし\n'
    if args.action != 'render':
        save_decisions_and_run(root, value, run)
    render_decisions(root, text)
    return {'ids': ids}


def render_decisions(root, text):
    output = root / DECISIONS_MD_FILE
    # 書き込み失敗時に保存済み JSON と異なる決定を渡さないよう、古い Markdown を削除する。
    output.unlink(missing_ok=True)
    write_atomic(output, '<!-- mr が生成。編集は mr decisions add / remove で行う -->\n' + text)


def safe_relative(cwd, name):
    path = Path(name)
    require(not path.is_absolute() and '..' not in path.parts and name not in ('', '.'),
            'unsafe relative file: ' + display_path(name))
    # A symlink itself is a file; do not follow directory links out of the root.
    require(path.parent == Path('.') or (cwd / path.parent).resolve().is_relative_to(cwd),
            'file parent escapes cwd: ' + display_path(name))
    return cwd / path


def head_exists(cwd):
    return run_command(['git', 'rev-parse', '--verify', 'HEAD'], cwd, allowed=(0, 128)).returncode == 0


def nul_paths(data):
    return [os.fsdecode(p) for p in data.split(b'\0') if p]


def status_records(cwd):
    return git(cwd, 'status', '--porcelain=v1', '-z', '--untracked-files=all')


def expand_path(cwd, path):
    if not path.is_dir() or path.is_symlink():
        return [str(path.relative_to(cwd))]
    return [str(p.relative_to(cwd)) for p in path.rglob('*')
            if '.git' not in p.relative_to(cwd).parts and (p.is_file() or p.is_symlink())]


def scope_files(run, *, include_changes=False):
    cwd = Path(run['cwd'])
    files = []
    if run['mode'] == 'paths':
        for name in run['paths']:
            path = cwd / name
            if run['git'] and path.is_dir() and not path.is_symlink():
                files.extend(nul_paths(git(cwd, '--literal-pathspecs', 'ls-files', '-z', '--cached', '--others',
                                           '--exclude-standard', '--', name)))
            else:
                files.append(name)
    else:
        records = status_records(cwd).split(b'\0')
        i = 0
        while i < len(records):
            record = records[i]
            i += 1
            if not record:
                continue
            files.append(os.fsdecode(record[3:]))
            if b'R' in record[:2] or b'C' in record[:2]:
                files.append(os.fsdecode(records[i]))
                i += 1
        if run['mode'] == 'base':
            files.extend(nul_paths(git(cwd, 'diff', '--name-only', '-z', run['base'] + '...HEAD')))
    if include_changes and run['mode'] == 'paths' and run['git'] and not head_exists(cwd):
        files.extend(scope_files(dict(run, mode='uncommitted')))
    return sorted({file for name in files for file in expand_path(cwd, cwd / name)})


def save_worktree_tree(cwd, directory, name):
    index = directory / (name + '.index')
    index.unlink(missing_ok=True)
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    if head_exists(cwd):
        git(cwd, 'read-tree', 'HEAD', env=env)
    else:
        git(cwd, 'read-tree', '--empty', env=env)
    git(cwd, 'add', '-A', env=env)
    require(not any(record.startswith(b'160000 ') for record in
                    git(cwd, 'ls-files', '--stage', '-z', env=env).split(b'\0')),
            'cannot snapshot gitlink: nested worktree content is not saved in a tree')
    ignored = git(cwd, 'ls-files', '-z', '-c', '-i', '--exclude-standard')
    git(cwd, 'update-index', '--add', '--remove', '-z', '--stdin', data=ignored, env=env)
    value = git(cwd, 'write-tree', env=env).strip()
    value = os.fsdecode(value)
    require(re.fullmatch(TREE_ID, value), 'invalid tree ID')
    write_atomic(directory / (name + '.tree'), value + '\n')
    return value


def snapshot(args, root, run):
    directory = args.directory.resolve()
    iteration = iteration_number(directory)
    require(not (directory / SNAPSHOT_MODE_FILE).exists(), 'snapshot already saved')
    require(not (directory / 'snapshot.json').exists(), 'snapshot already attempted')
    cwd = Path(run['cwd'])
    error = None
    if run['git']:
        try:
            save_worktree_tree(cwd, directory, 'snapshot')
        except EXPECTED_ERRORS as problem:
            error = str(problem)
            (directory / 'snapshot.tree').unlink(missing_ok=True)
        else:
            write_atomic(directory / SNAPSHOT_MODE_FILE, 'tree\n')
            return {'mode': 'tree'}
    files, _, _ = iteration_files(directory, run, iteration)
    excluded = []
    positions, errors = finding_locations(load_ledger(root))
    excluded.extend(error['reason'] for error in errors)
    for name, _ in positions:
        try:
            safe_relative(cwd, name)
        except Failure as problem:
            excluded.append(str(problem))
        else:
            files.extend(expand_path(cwd, cwd / name))
    copied = []
    for name in sorted(set(files)):
        source = safe_relative(cwd, name)
        if not source.exists() and not source.is_symlink():
            continue
        require(not (source.is_dir() and not source.is_symlink()), 'cannot copy directory: ' + display_path(name))
        copy_root = directory / 'snapshot'
        require(not copy_root.is_symlink(), 'snapshot directory must not be a link')
        destination = safe_relative(copy_root, name)
        require(not any(parent.is_symlink() for parent in destination.parents
                        if parent.is_relative_to(copy_root)), 'snapshot parent must not be a link: ' + display_path(name))
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A retry may replace a link left by a failed copy; never write through it.
        destination.unlink(missing_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)
        copied.append(name)
    write_atomic(directory / 'snapshot.files', b''.join(os.fsencode(p) + b'\0' for p in copied))
    save_json(directory / 'snapshot.json', {'treeError': error, 'excluded': excluded})
    write_atomic(directory / SNAPSHOT_MODE_FILE, 'copy\n')
    return {'mode': 'copy', 'treeError': error}


def location(text):
    match = re.fullmatch(r'(.+):(\d+|-)(?:-\d+)?', text.strip())
    require(match is not None, 'invalid location: ' + text)
    return git_path(match[1]), None if match[2] == '-' else int(match[2])


def other_locations(text):
    match = re.fullmatch(r'(.+?)（他: (.+)）', text, re.S)
    if not match:
        return text, []
    positions = ['']
    for token in re.findall(r'"(?:[^"\\]|\\.)*"|[,、]|[^",、]+|"', match[2]):
        if token in (',', '、'):
            positions.append('')
        else:
            positions[-1] += token
    return match[1], positions


def finding_locations(ledger):
    positions, errors = [], []
    for item in ledger['findings']:
        if item['status'] != 'unresolved':
            continue
        positions.append((item['file'], item['line']))
        for position in other_locations(item['problem'])[1]:
            position = position.strip()
            try:
                positions.append(location(position))
            except Failure as error:
                errors.append({'file': position, 'reason': str(error)})
    return positions, errors


def display_path(name):
    # JSON quoting preserves undecodable POSIX bytes as reversible surrogate escapes.
    return json.dumps(name) if any(0xD800 <= ord(char) <= 0xDFFF for char in name) else name


def saved_mode(directory):
    mode = (directory / SNAPSHOT_MODE_FILE).read_text(encoding='utf-8').strip()
    require(mode in ('tree', 'copy'), 'invalid snapshot.mode')
    return mode


def quote_git_path(name):
    # Keep spaces quoted: GNU diff labels have no Git-style trailing tab.
    if all(32 < byte < 127 and byte not in (ord('"'), ord('\\')) for byte in os.fsencode(name)):
        return name
    return '"' + ''.join(chr(byte) if 32 <= byte < 127 and byte not in (ord('"'), ord('\\'))
                         else f'\\{byte:03o}' for byte in os.fsencode(name)) + '"'


def copy_file_diff(directory, cwd, name):
    saved_path = directory / 'snapshot' / name
    current = safe_relative(cwd, name)
    kinds = [path.is_symlink() for path in (saved_path, current)]
    modes = ['120000' if path.is_symlink() else
             '100755' if path.exists() and path.lstat().st_mode & 0o111 else '100644'
             for path in (saved_path, current)]
    with tempfile.TemporaryDirectory() as temporary:
        paths = []
        for index, path in enumerate((saved_path, current)):
            if path.is_symlink():
                saved = Path(temporary) / str(index)
                saved.write_bytes(os.fsencode(os.readlink(path)) + b'\n')
                paths.append(saved)
            else:
                paths.append(path)
        old_label = quote_git_path('a/' + name)
        new_label = quote_git_path('b/' + name)
        result = run_command(['diff', '-uN', '--label', old_label,
                              '--label', new_label,
                              '--', *map(str, paths)], cwd, allowed=(0, 1))
        patch = result.stdout
        if modes[0] != modes[1]:
            mode_lines = ('deleted file mode ' + modes[0] + '\n' if not current.exists() and not current.is_symlink()
                          else 'old mode ' + modes[0] + '\nnew mode ' + modes[1] + '\n')
            patch = (f'diff --git {old_label} {new_label}\n' + mode_lines).encode() + patch
        content = paths[1].read_bytes() if paths[1].is_file() else b''
        return patch, {'present': current.exists() or current.is_symlink(),
                       'symlink': kinds[1], 'executable': modes[1] == '100755', 'hash': digest(content)}


def fixdiff(args, root, run):
    directory = args.directory.resolve()
    previous = load_fixdiff_state(directory) if (directory / FIXDIFF_FILE).exists() else None
    require(previous is None or not previous['afterCheck'],
            'after-check already completed')
    if args.after_check:
        require(previous is not None,
                'after-check requires one fresh fixdiff and may run only once')
    # A failed regeneration must not leave an older diff marked complete.
    (directory / FIXDIFF_FILE).unlink(missing_ok=True)
    mode = saved_mode(directory)
    cwd = Path(run['cwd'])
    if mode == 'tree':
        (directory / 'after.tree').unlink(missing_ok=True)
        before_tree = (directory / 'snapshot.tree').read_text(encoding='utf-8').strip()
        require(re.fullmatch(TREE_ID, before_tree), 'invalid snapshot tree')
        after = save_worktree_tree(cwd, directory, 'after')
        patch = plain_diff(cwd, 'diff-tree', '-p', '-r', '--no-renames', before_tree, after)
        state = {'tree': after}
    else:
        manifest = (directory / 'snapshot.files').read_bytes()
        require(not manifest or manifest.endswith(b'\0'), 'invalid snapshot.files')
        chunks, files = [], {}
        for name in nul_paths(manifest):
            patch, files[name] = copy_file_diff(directory, cwd, name)
            chunks.append(patch)
        patch = b''.join(chunks)
        state = {'diffHash': digest(patch), 'files': files}
    write_atomic(directory / FIX_DIFF_FILE, patch)
    result = {'mode': mode, 'empty': not patch, 'changed': previous is not None and
              state != previous['state'], 'state': state, 'diffHash': digest(patch),
              'afterCheck': args.after_check}
    save_json(directory / FIXDIFF_FILE, result)
    return result


def role_texts():
    text = (SKILL / 'references/roles.md').read_text(encoding='utf-8')
    matches = list(re.finditer(r'^## \d+\. .+?（role-([a-z-]+)\.md[^\n]*\n', text, re.M))
    slugs = [match[1] for match in matches]
    require(len(set(slugs)) == len(slugs) and 'general' in slugs, 'invalid role catalog')
    roles = {}
    for match in matches:
        end = text.find('\n## ', match.end())
        body = text[match.end():end if end >= 0 else len(text)].strip()
        require(body, 'empty role: ' + match[1])
        roles[match[1]] = body
    return roles


def role_list(value):
    roles = value.split(',') if value else []
    require(len(roles) == len(set(roles)) and set(roles) <= set(role_texts()) - {'general'},
            'unknown or repeated specialist role')
    require(len(roles) <= MAX_SPECIALISTS and
            len(set(roles) - set(DEFAULT_SPECIALISTS)) <= MAX_OPTIONAL_SPECIALISTS,
            'too many specialist roles')
    return roles


def target_root(args, root):
    requested = args.cwd.resolve()
    require(requested.is_dir(), 'cwd must be a directory')
    probe = run_command(['git', 'rev-parse', '--show-toplevel'], requested, allowed=(0, 128))
    is_git = probe.returncode == 0
    cwd = Path(os.fsdecode(probe.stdout).removesuffix('\n')) if is_git else requested
    require(not root.is_relative_to(cwd), 'review directory must be outside target')
    return requested, cwd, is_git


def restore_state(originals, created, error):
    for path, original in originals.items():
        try:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                write_atomic(path, original)
        except BaseException as rollback_error:
            error.__notes__ = [*getattr(error, '__notes__', []), f'{display_path(str(path))}: {rollback_error}']
    for directory in reversed(created):
        try:
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        except BaseException as rollback_error:
            error.__notes__ = [*getattr(error, '__notes__', []), f'{display_path(str(directory))}: {rollback_error}']


def init(args, root, run):
    require(not (root / RUN_FILE).exists() and not (root / LEDGER_FILE).exists() and
            not (root / DECISIONS_FILE).exists() and not (root / DECISIONS_FILE).is_symlink() and
            not (root / DECISIONS_MD_FILE).exists() and not (root / DECISIONS_MD_FILE).is_symlink() and
            not (root / CARRIED_FILE).exists() and not (root / CARRIED_FILE).is_symlink(),
            'review already initialized')
    requested, cwd, is_git = args.target
    paths = []
    for name in args.path:
        path = Path(os.path.abspath(requested / name))
        require(path.exists() or path.is_symlink(), 'target does not exist: ' + display_path(name))
        require(path.is_relative_to(cwd), 'target spans multiple roots')
        if is_git:
            path_root = os.fsdecode(git(path if path.is_dir() and not path.is_symlink() else path.parent,
                                       'rev-parse', '--show-toplevel')).removesuffix('\n')
            require(Path(path_root) == cwd, 'target spans multiple repositories')
        paths.append(str(path.relative_to(cwd)))
    mode, base = 'paths', None
    if not paths:
        require(is_git, 'non-git target requires --path')
        if status_records(cwd):
            mode = 'uncommitted'
        else:
            candidates = []
            symbolic = run_command(['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'], cwd,
                                   allowed=(0, 1, 128))
            if symbolic.returncode == 0:
                candidates.append(os.fsdecode(symbolic.stdout).strip())
            candidates.extend(['main', 'master'])
            for candidate in candidates:
                result = run_command(['git', 'rev-parse', '--verify', candidate], cwd, allowed=(0, 128))
                if result.returncode == 0:
                    base = os.fsdecode(result.stdout).strip()
                    base_name = candidate
                    break
            require(base is not None, 'default branch not found; specify target')
            require(git(cwd, 'diff', '--name-only', base + '...HEAD'), 'empty review scope')
            mode = 'base'
    roles = role_list(args.roles)
    require(args.diff_budget > 0 and args.timeout > 0 and args.ja_timeout > 0 and
            math.isfinite(args.timeout) and math.isfinite(args.ja_timeout), 'limits must be positive and finite')
    excluded = set(args.exclude)
    if args.only:
        excluded.update(set(REVIEWERS) - set(args.only))
    run = {'cwd': str(cwd), 'git': is_git, 'paths': paths, 'mode': mode, 'base': base,
           'profile': args.profile, 'roles': roles, 'excluded': sorted(excluded),
           'reviewerSelectionVersion': REVIEWER_SELECTION_VERSION,
           'jaReview': args.ja_review, 'jaSkill': str(args.ja_skill.expanduser().resolve()),
           'diffBudget': args.diff_budget, 'timeout': args.timeout, 'jaTimeout': args.ja_timeout,
           'taskSequence': 0, 'tasks': {}, 'confirmIterations': []}
    branch = 'non-git'
    if is_git:
        run['branch'] = current_branch(cwd)
        branch_result = run_command(['git', 'symbolic-ref', '--short', '-q', 'HEAD'], cwd, allowed=(0, 1))
        branch = os.fsdecode(branch_result.stdout).strip() or 'detached HEAD'
    scope = ', '.join(map(display_path, paths)) if paths else base_name if mode == 'base' else 'HEAD'
    run['baseSummary'] = args.base_summary or f'{mode}: {branch}, {scope}; {len(scope_files(run))} files'
    selected = set(REVIEWERS) - excluded
    if not args.ja_review:
        selected.discard('ja-review')
    require(selected, 'all reviewers excluded')
    require(selected - {'agy', 'ja-review'} or shutil.which('agy'), 'agy not installed')
    ledger = {'reviewId': root.name, 'iteration': 1, 'findings': []}
    value = {'reviewId': root.name, 'decisions': []}
    imported = standing_decisions(cwd, value, ledger, run, args.no_standing_decisions)
    names = [RUN_FILE, LEDGER_FILE, LEDGER_MD_FILE, 'ledger.render.md']
    for name in names:
        path = root / name
        require(not path.is_symlink() and (path.is_file() or not path.exists()),
                display_path(str(path)) + ': review state file must be a regular file')
    carry_source = Path(os.path.abspath(requested / args.carry_from)) if args.carry_from else None
    standing_value = dict(value, decisions=[dict(item) for item in value['decisions']])
    carried = carry_from(carry_source, run, value, ledger) if carry_source else None
    decisions_saved = bool(imported['count'] or carried and carried[1]['decisions'])
    if decisions_saved:
        validate_decisions(value, ledger, run)
        # 出所の併合で初回の2節が1節になる場合があるため、全件の取り込みが済んでから検査する。
        try:
            decisions_text = bounded_decisions_markdown(value)
        except Failure as error:
            if carried and carried[1]['decisions']:
                try:
                    bounded_decisions_markdown(standing_value)
                except Failure as standing_error:
                    error = standing_error
                else:
                    raise Failure(display_path(str(carry_source / DECISIONS_FILE)) +
                                  f': {error} (remove --carry-from to start without carried findings and decisions)') from error
            paths = ', '.join(display_path(source['path']) for source in imported['sources'] if source['ids'])
            raise Failure(f'{paths}: {error}') from error
        names.extend((DECISIONS_FILE, DECISIONS_MD_FILE))
    if carried:
        names.append(CARRIED_FILE)
    originals = {root / name: (root / name).read_bytes() if (root / name).exists() else None
                 for name in names}
    directory = iteration_dir(root, 1)
    existed = directory.exists()
    try:
        save_json(root / RUN_FILE, run)
        save_json(root / LEDGER_FILE, ledger)
        render(root, ledger)
        if decisions_saved:
            save_json(root / DECISIONS_FILE, value)
            render_decisions(root, decisions_text)
        directory.mkdir(exist_ok=True)
        if carried:
            data = validate_carried(carried[0])
            findings = data['findings']
            paths_by_id = {item['id']: carried_finding_paths(cwd, item) for item in findings}
            changes = carried_changes(cwd, data['tree'],
                                      {path for paths in paths_by_id.values() for path in paths if path is not None})
            for item in findings:
                item['changed'] = aggregate_flags([changes.get(path) for path in paths_by_id[item['id']]])
            save_json(root / CARRIED_FILE, data)
    except BaseException as error:
        restore_state(originals, [] if existed else [directory], error)
        raise
    return dict(run, standingDecisions=imported, **({'carried': carried[1]} if carried else {}))


def validate_carried(value):
    require(isinstance(value, dict) and set(value) == {'version', 'from', 'tree', 'findings', 'skipped',
                                                       'unresolvedNotCarried'} and
            type(value['version']) is int and value['version'] == CARRIED_VERSION and nonempty(value['from']) and
            (value['tree'] is None or isinstance(value['tree'], str) and re.fullmatch(TREE_ID, value['tree'])) and
            isinstance(value['findings'], list) and isinstance(value['skipped'], dict) and
            value['skipped'].keys() - {'changed'} == {'outOfScope', 'missing', 'generation'} and
            all(type(n) is int and n >= 0 for n in (*value['skipped'].values(), value['unresolvedNotCarried'])),
            'invalid carried findings')
    seen = set()
    origins = set()
    for item in value['findings']:
        require(isinstance(item, dict) and set(item) == set(CARRIED_FIELDS) and
                re.fullmatch(r'P[1-9]\d*', str(item['id'])) and item['id'] not in seen and
                all(nonempty(item[key]) for key in ('reviewId', 'originalId', 'file', 'problem', 'reason', 'source')) and
                (item['reviewId'], item['originalId']) not in origins and
                item['status'] in CARRIED_STATES and item['severity'] in SEVERITIES.values() and
                positive_int(item['line']) and positive_int(item['generation']) and
                item['generation'] <= CARRY_MAX_GENERATIONS and
                (item['changed'] is None or type(item['changed']) is bool),
                'invalid carried finding')
        seen.add(item['id'])
        origins.add((item['reviewId'], item['originalId']))
    return value


def load_carried(directory):
    path = directory / CARRIED_FILE
    require_archive_source(path, 'carried', optional=True)
    try:
        return validate_carried(read_json(path)) if path.exists() else None
    except EXPECTED_ERRORS as error:
        raise Failure(display_path(str(path)) + ': ' + str(error)) from error


def carried_counts(findings):
    return {'rejected': sum(i['status'] == 'rejected' for i in findings),
            'onHold': sum(i['status'] == 'on_hold' for i in findings)}


def carried_action(args, root, run):
    value = load_carried(root)
    require(value is not None, display_path(str(root / CARRIED_FILE)) + ': carried file not found')
    findings = value['findings']
    ids = []
    if args.action == 'remove':
        require(args.ids, 'carried finding IDs required')
        requested = set(args.ids)
        require(requested <= {item['id'] for item in findings}, 'unknown carried finding ID')
        ids = [item['id'] for item in findings if item['id'] in requested]
        findings = [item for item in findings if item['id'] not in requested]
        save_json(root / CARRIED_FILE, validate_carried(dict(value, findings=findings)))
    return {'ids': ids, **carried_counts(findings)}


def carried_path(cwd, name):
    try:
        relative = Path(os.path.abspath(cwd / name)).relative_to(cwd)
        return safe_relative(cwd, str(relative)).relative_to(cwd)
    except (Failure, OSError, ValueError, RuntimeError):
        return None


def carried_changes(cwd, tree, files):
    # 未コミットの変更も比べるため、対象リポジトリのオブジェクトに今の作業ツリーを保存する。
    # 木にないファイルと読めない木は判定しない。
    if tree is None or not files:
        return {}
    try:
        with tempfile.TemporaryDirectory() as temporary:
            current = save_worktree_tree(cwd, Path(temporary), 'carry')
        known = set(nul_paths(git(cwd, 'ls-tree', '-r', '-z', '--name-only', tree)))
        changed = set(nul_paths(git(cwd, 'diff-tree', '-r', '-z', '--name-only', '--no-renames', tree, current)))
    except EXPECTED_ERRORS:
        return {}
    return {path: str(path) in changed for path in files if str(path) in known}


def read_carry_source(directory):
    require(not directory.is_symlink() and directory.is_dir(),
            display_path(str(directory)) + ': carry source must be a directory')
    for name in (CARRY_META_FILE, LEDGER_FILE, DECISIONS_FILE, CARRIED_FILE):
        path = directory / name
        require(not path.is_symlink() and (path.is_file() or name == CARRIED_FILE and not path.exists()),
                display_path(str(path)) + ': carry source file must be a regular file')
    meta_path = display_path(str(directory / CARRY_META_FILE))
    try:
        meta = read_json(directory / CARRY_META_FILE)
    except EXPECTED_ERRORS as error:
        raise Failure(meta_path + ': ' + str(error)) from error
    digests = {}

    def read_file(name, validate):
        path = directory / name
        try:
            data = path.read_bytes()
            digests[name] = digest(data)
            return validate(parse_json(data.decode('utf-8')))
        except EXPECTED_ERRORS as error:
            raise Failure(display_path(str(path)) + ': ' + str(error)) from error

    ledger = read_file(LEDGER_FILE, validate_ledger)
    require(isinstance(meta, dict) and {'version', 'reviewId', 'cwd', 'branch', 'tree'} <= meta.keys() and
            type(meta['version']) is int and meta['version'] == CARRY_META_VERSION and
            meta['reviewId'] == ledger['reviewId'] and isinstance(meta['cwd'], str) and
            (meta['branch'] is None or isinstance(meta['branch'], str)) and
            (meta['tree'] is None or isinstance(meta['tree'], str) and re.fullmatch(TREE_ID, meta['tree'])) and
            type(meta.get('carried', False)) is bool and ('carried' not in meta or 'digests' in meta),
            meta_path + ': invalid carry source')
    counts = meta.get('ledger')
    require(counts == ledger_counts(ledger) and all(type(count) is int for count in counts.values()),
            meta_path + ': invalid carry source')
    # 写しには run.json がないので、決定事項の採番の上限は検査しない。
    decisions = read_file(DECISIONS_FILE, lambda value: validate_decisions(value, ledger, {'decisionSequence': math.inf}))
    carried = read_file(CARRIED_FILE, validate_carried) if (directory / CARRIED_FILE).exists() else None
    require(meta.get('carried', False) == (carried is not None), meta_path + ': invalid carry source')
    if 'digests' in meta:
        expected = meta['digests']
        require(isinstance(expected, dict) and expected.keys() == digests.keys() and
                all(isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{64}', value) for value in expected.values()),
                meta_path + ': invalid carry source')
        require(all(expected[name].lower() == value for name, value in digests.items()),
                meta_path + ': invalid carry source')
    return meta, ledger, decisions, carried


def carry_from(source, run, value, ledger):
    prefix = display_path(str(source)) + ': '
    require(run['git'], prefix + 'carry requires a git target')
    meta, previous, decisions, carried = read_carry_source(source)
    require(meta['cwd'] == run['cwd'], prefix + 'carry source is for another repository')
    branch = run['branch']
    # 却下・保留の前提はそのブランチの変更に対するものなので、同じブランチでだけ引き継ぐ。
    require(branch is not None and meta['branch'] is not None, prefix + 'carry requires a branch (detached HEAD)')
    require(meta['branch'] == branch, prefix + 'carry source is for another branch')
    items = {(meta['reviewId'], item['id']): dict(item, reviewId=meta['reviewId'], originalId=item['id'], generation=1)
             for item in previous['findings'] if item['status'] in CARRIED_STATES}
    skipped = {'outOfScope': 0, 'missing': 0, 'generation': 0, 'changed': 0}
    for item in (carried or {'findings': []})['findings']:
        require(item['reviewId'] != meta['reviewId'], prefix + 'carry source review id collides with a carried finding'
                ' (start again with a different review directory name)')
        if item['generation'] + 1 > CARRY_MAX_GENERATIONS:
            skipped['generation'] += 1
            continue
        # 前提を確かめ直していない項目が再報告不要の一覧に戻るのを防ぐ。
        if item['changed'] is not False:
            skipped['changed'] += 1
            continue
        items[item['reviewId'], item['originalId']] = dict(item, generation=item['generation'] + 1)
    cwd = Path(run['cwd'])
    scope = set(scope_files(run))
    kept = []
    for key in sorted(items, key=lambda key: (key[0], natural_id_key(key[1]))):
        item = items[key]
        relative = carried_path(cwd, item['file'])
        if relative is None or str(relative) not in scope:
            skipped['outOfScope'] += 1
            continue
        path = cwd / relative
        # 対象範囲と同じくリンク自体をファイルとして扱い、切れたリンクも存在するとみなす。
        if not path.is_symlink() and not path.exists():
            skipped['missing'] += 1
        else:
            kept.append(item)
    findings = [{field: (f'P{number}' if field == 'id' else None if field == 'changed'
                         else item[field]) for field in CARRIED_FIELDS} for number, item in enumerate(kept, 1)]
    # 出所が常設だけの決定は、今回の常設の取り込みに任せる。
    entries = ((index, {key: raw[key] for key in ('type', 'body', 'reason')})
               for index, raw in enumerate(decisions['decisions'])
               if not raw.get('sources') or 'carried' in raw['sources'])
    try:
        ids = import_decisions(entries, source / DECISIONS_FILE, value, ledger, run, 'carried')
    except Failure as error:
        raise Failure(f'{error} (remove --carry-from to start without carried findings and decisions)') from error
    unresolved = sum(item['status'] == 'unresolved' for item in previous['findings'])
    data = {'version': CARRIED_VERSION, 'from': meta['reviewId'], 'tree': meta['tree'], 'findings': findings,
            'skipped': skipped, 'unresolvedNotCarried': unresolved}
    summary = {'from': meta['reviewId'], **carried_counts(findings), 'skipped': skipped,
               'unresolvedNotCarried': unresolved, 'decisions': len(ids)}
    return data, summary


def report_format():
    text = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
    heading = '### 共通報告フォーマット（全レビュアーに指示する）'
    require(text.count(heading) == 1, 'common report heading missing or duplicated')
    section = text.split(heading, 1)[1]
    match = re.search(r'```\n(.+?)\n```', section, re.S)
    require(match is not None, 'common report block missing')
    return match[1]


def file_body(cwd, name):
    path = safe_relative(cwd, name)
    if path.is_symlink():
        return f'{FILE_HEADER}{display_path(name)}\n[リンク] → {display_path(os.readlink(path))}\n'
    if not path.is_file():
        return ''
    data = path.read_bytes()
    if b'\0' in data:
        return f'{FILE_HEADER}{display_path(name)}\n[バイナリ]\n'
    return f'{FILE_HEADER}{display_path(name)}\n' + data.decode('utf-8', 'replace') + '\n'


def scoped_git_diff(run):
    cwd = Path(run['cwd'])
    base = os.fsdecode(git(cwd, 'merge-base', run['base'], 'HEAD')).strip() if run['mode'] == 'base' else 'HEAD'
    paths = run['paths'] if run['mode'] == 'paths' else []
    return plain_diff(cwd, 'diff', base, paths=paths)


def untracked_files(run):
    paths = ['--', *run['paths']] if run['mode'] == 'paths' else []
    return nul_paths(git(Path(run['cwd']), '--literal-pathspecs', 'ls-files', '--others',
                         '--exclude-standard', '-z', *paths))


def target_patch(run):
    cwd = Path(run['cwd'])
    if head_exists(cwd):
        parts = [scoped_git_diff(run)]
        parts.extend(file_body(cwd, name).encode('utf-8') for name in untracked_files(run))
    else:
        parts = [file_body(cwd, name).encode('utf-8') for name in scope_files(run, include_changes=True)]
    return b'\n'.join(parts)


def rereview_changes(directory, run, touched=None):
    files = set()
    cwd = Path(run['cwd'])
    scoped = set(scope_files(run))
    baseline = after = None
    copy_baselines = {}
    for number in range(1, iteration_number(directory)):
        previous = iteration_dir(directory.parent, number)
        if not (previous / FIXDIFF_FILE).exists():
            continue
        state = valid_diff(previous, touched=touched)
        if state['mode'] != 'tree':
            for name in state['state']['files']:
                # Parent Git cannot express the contents of a nested repository.
                nested = run['git'] and any((parent / '.git').exists() for parent in (cwd / name).parents
                                            if parent != cwd and parent.is_relative_to(cwd))
                if not nested and (run['mode'] != 'paths' or name in scoped):
                    continue
                copy_baselines.setdefault(name, previous)
            continue
        if run['mode'] != 'paths':
            continue
        before = (previous / 'snapshot.tree').read_text(encoding='utf-8').strip()
        if baseline is None:
            baseline = before
        after = state['state']['tree']
        names = set(nul_paths(git(cwd, 'diff-tree', '--no-commit-id', '--name-only', '-r',
                                  '-z', before, after))) - scoped
        files.update(names)
    patches = []
    for name, previous in sorted(copy_baselines.items()):
        patch, current = copy_file_diff(previous, cwd, name)
        if patch or not current['present']:
            files.add(name)
            patches.append(patch)
    if baseline is not None and files:
        patches.append(plain_diff(cwd, 'diff-tree', '-p', '-r', '--no-renames', baseline, after,
                                  paths=sorted(files)))
    return files, patches


def iteration_files(directory, run, iteration, *, touched=None):
    extra_files, fixes = rereview_changes(directory, run, touched) if iteration > 1 else (set(), [])
    files = sorted(set(scope_files(run, include_changes=iteration > 1)) | extra_files)
    return files, extra_files, fixes


def git_path(text):
    if not text.startswith('"'):
        return text
    require(text.endswith('"'), 'invalid quoted git path')
    if re.search(r'(?<!\\)\\ud[c-f][0-9a-f]{2}', text):
        try:
            return parse_json(text)
        except ValueError as error:
            raise Failure('invalid JSON path: ' + str(error)) from error
    data = text[1:-1].encode('utf-8')
    result = bytearray()
    i = 0
    escapes = {ord('n'): 10, ord('r'): 13, ord('t'): 9, ord('b'): 8,
               ord('f'): 12, ord('v'): 11, ord('a'): 7, ord('\\'): ord('\\'), ord('"'): ord('"')}
    while i < len(data):
        if data[i] != ord('\\'):
            result.append(data[i])
            i += 1
            continue
        i += 1
        require(i < len(data), 'invalid git path escape')
        if ord('0') <= data[i] <= ord('7'):
            part = data[i:i + 3]
            require(len(part) == 3 and all(ord('0') <= b <= ord('7') for b in part), 'invalid octal git path')
            result.append(int(part, 8))
            i += 3
        else:
            require(data[i] in escapes, 'unknown git path escape')
            result.append(escapes[data[i]])
            i += 1
    return os.fsdecode(bytes(result))


def diff_header_path(raw, prefix):
    name = raw[4:].split('\t', 1)[0]
    name = git_path(name) if name.startswith('"') else name
    return name[2:] if name.startswith(prefix) else name


def diff_lines(patch, *, git_headers=False):
    """Yield (path, line, kind) with the new filename (old for a deleted file).

    kind is '+', '-', 'header', or 'binary'. With git_headers, also yield
    'header' for diff --git so that mode-only changes are seen. line is the new-side line number
    (at least 1), including for '-'; header and binary use 0.
    Track hunk counts so body lines cannot become file headers.
    """
    path = old_path = None
    line, old_left, new_left = 0, 0, 0
    for raw in patch.split('\n'):
        if old_left or new_left:
            if raw.startswith('+'):
                yield path, max(1, line), '+'
                line, new_left = line + 1, new_left - 1
            elif raw.startswith('-'):
                yield path, max(1, line), '-'
                old_left -= 1
            elif raw.startswith(' '):
                line, old_left, new_left = line + 1, old_left - 1, new_left - 1
            continue
        if raw.startswith('diff --git '):
            path = old_path = None
            header = raw[len('diff --git '):]
            if header.startswith('"'):
                tokens = re.findall(r'"(?:[^"\\]|\\.)*"|\S+', header)
                if len(tokens) == 2:
                    path = git_path(tokens[1])[2:]
            else:
                for split in re.finditer(r' (?:b/|"b/)', header):
                    if header[:split.start()][2:] == header[split.start() + 1:][2:]:
                        path = header[split.start() + 3:]
                        break
                if path is None:
                    split = re.search(r' (?:b/|"b/)', header)
                    if split:
                        path = git_path(header[split.start() + 1:])[2:]
            if git_headers and path is not None:
                yield path, 0, 'header'
        elif raw.startswith('--- '):
            path = None
            old_path = diff_header_path(raw, 'a/')
        elif raw.startswith('rename to '):
            path = git_path(raw[len('rename to '):])
        elif raw.startswith('+++ '):
            path = diff_header_path(raw, 'b/')
            if path == '/dev/null':
                path = old_path
            yield path, 0, 'header'
        elif raw.startswith(('Binary files ', 'GIT binary patch')):
            if raw.startswith('Binary files '):
                match = re.fullmatch(r'Binary files ("(?:[^"\\]|\\.)*"|\S+) and ("(?:[^"\\]|\\.)*"|\S+) differ', raw)
                if match:
                    old, new = (git_path(part) for part in match.groups())
                    if new.startswith('b/'):
                        path = new[2:]
                    elif new == '/dev/null' and old.startswith('a/'):
                        path = old[2:]
            require(path is not None, 'cannot locate binary diff')
            yield path, 0, 'binary'
        elif raw.startswith('@@ '):
            match = DIFF_HUNK.fullmatch(raw)
            require(match is not None and path is not None, 'invalid diff hunk')
            old_left = int(match[1]) if match[1] is not None else 1
            line = int(match[2])
            new_left = int(match[3]) if match[3] is not None else 1


def changed_lines(patch, *, additions_only=False):
    changed, binary = {}, set()
    for path, line, kind in diff_lines(patch):
        if kind == 'binary':
            binary.add(path)
        elif kind == 'header':
            changed.setdefault(path, set())
        elif kind == '+' or (kind == '-' and not additions_only):
            changed[path].add(line)
    return changed, binary


def append_span(spans, number):
    if spans and number == spans[-1][1] + 1:
        previous = f'{spans[-1][0]}-{spans[-1][1]}'
        spans[-1][1] = number
        return len(f'{spans[-1][0]}-{number}') - len(previous)
    spans.append([number, number])
    return len(f'{number}-{number}') + (len(SPAN_SEPARATOR) if len(spans) > 1 else 0)


def format_spans(spans):
    return SPAN_SEPARATOR.join(f'{start}-{end}' for start, end in spans)


def ja_file_text(cwd, name):
    path = safe_relative(cwd, name)
    if path.is_symlink() or not path.is_file() or any(p in JA_EXCLUDED_DIRS for p in Path(name).parts) or \
            '.min.' in path.name or path.name.endswith('.lock') or \
            path.name in JA_EXCLUDED_FILES:
        return None
    data = path.read_bytes()
    if b'\0' in data:
        return None
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return None
    return text if JA_TEXT.search(text) else None


def ja_chunk_end(numbered, start, lines, overhead):
    end, size, spans = start, overhead, []
    target_size = len('全行'.encode()) if lines is None else 0
    while end < len(numbered):
        is_target = lines is not None and end + 1 in lines
        increment = append_span([span[:] for span in spans[-1:]], end + 1) if is_target else 0
        next_size = size + len(numbered[end].encode())
        if next_size + target_size + increment > JA_BATCH_LIMIT:
            break
        if is_target:
            append_span(spans, end + 1)
        target_size += increment
        size = next_size
        end += 1
    return end, spans


def ja_file_chunks(name, text, lines, header):
    body = text.split('\n')
    if body and body[-1] == '':
        body.pop()
    numbered = [f'{n}: {line.rstrip(chr(13))}\n' for n, line in enumerate(body, 1)]
    chunks, start = [], 0
    base_prefix = f'{FILE_HEADER}{display_path(name)}\n=== 指摘対象の行: '
    overhead = len((header + base_prefix + '\n').encode())
    while start < len(numbered):
        end, spans = ja_chunk_end(numbered, start, lines, overhead)
        if end == start and lines is not None and start + 1 not in lines:
            start += 1
            continue
        require(end > start, 'single ja line exceeds batch limit: ' + display_path(name))
        if lines is None or spans:
            target = '全行' if lines is None else format_spans(spans)
            chunks.append(base_prefix + target + '\n' + ''.join(numbered[start:end]))
        start = end
    return chunks


def ja_batches(directory, run, files, ranges, decisions=''):
    skill = Path(run['jaSkill'])
    if skill.is_file():
        skill = skill.parent
    template = skill / 'references/prompt.md'
    if not template.is_file() or not (skill / 'SKILL.md').is_file() or not shutil.which('agy'):
        return []
    header = template.read_text(encoding='utf-8') + '\n'
    require(len(header.encode()) < JA_BATCH_LIMIT, 'ja template exceeds batch limit')
    header += decisions
    require(len(header.encode()) < JA_BATCH_LIMIT, 'ja template with decisions exceeds batch limit')
    batches, batch = [], header
    cwd = Path(run['cwd'])
    for name in files:
        text = ja_file_text(cwd, name)
        lines = ranges.get(name)
        if text is None or lines == set():
            continue
        if lines is not None and not any(JA_TEXT.search(line)
                                         for n, line in enumerate(text.split('\n'), 1) if n in lines):
            continue
        for chunk in ja_file_chunks(name, text, lines, header):
            if len((batch + chunk).encode()) > JA_BATCH_LIMIT:
                batches.append(batch)
                batch = header
            batch += chunk
    if batch != header:
        batches.append(batch)
    jobs = []
    for n, text in enumerate(batches, 1):
        prompt = directory / 'ja-review' / f'batch-{n}.txt'
        write_atomic(prompt, text)
        jobs.append(make_job('agy', 'ja-review', JOB_MODELS['ja-review']['agy']['general'],
                             prompt, prompt.parent / f'out-{n}.md', run['jaTimeout']))
    return jobs


def make_job(cli, source, model_spec, prompt, output, timeout):
    model, effort = model_spec
    return {'cli': cli, 'source': source, 'model': model, 'effort': effort,
            'prompt': str(prompt), 'output': str(output), 'timeout': timeout}


def iteration_number(directory):
    match = re.fullmatch(r'iter-(\d+)', directory.name)
    require(match is not None and 1 <= int(match[1]) <= MAX_ITERATIONS,
            f'iteration must be iter-1 through iter-{MAX_ITERATIONS}')
    return int(match[1])


def iteration_dir(root, number):
    return root / f'iter-{number}'


def prompt_finding_lines(findings, statuses, reconsider=()):
    return '\n'.join(f"{i['id']} {display_path(i['file'])}:{i['line']} {i['problem']} 理由: {i['reason']}"
                     for i in findings if i['status'] in statuses and i['id'] not in reconsider)


def carried_finding_paths(cwd, item):
    paths = [carried_path(cwd, item['file'])]
    for position in other_locations(item['problem'])[1]:
        try:
            name, _ = location(position)
        except (Failure, ValueError):
            # 手入力の本文で位置として読めない箇所は、変更の有無を判定できない。
            paths.append(None)
        else:
            paths.append(carried_path(cwd, name))
    return paths


def carried_finding_touched(cwd, item, touched):
    return not touched.isdisjoint(carried_finding_paths(cwd, item))


def prompt_carried(cwd, carried, touched):
    findings = carried['findings'] if carried else []
    if touched:
        findings = [item for item in findings if not carried_finding_touched(cwd, item, touched)]
    # 保留は前提が変わっていないと確かめられたものだけを載せる。
    # 却下は判定不能でも注記を付ければ具体例を添えて再指摘できるため残す。
    held = [i for i in findings if i['status'] == 'on_hold' and i['changed'] is False]
    rejected = [i if i['changed'] is False else dict(i, reason=i['reason'] + '（ファイルの変更は判定不能）')
                for i in findings if i['status'] == 'rejected' and i['changed'] is not True]
    sections = []
    if held:
        sections.append(CARRIED_HELD_HEADING + '\n' + prompt_finding_lines(held, ('on_hold',)))
    if rejected:
        sections.append(CARRIED_REJECTED_HEADING + '\n' + prompt_finding_lines(rejected, ('rejected',)))
    text = '\n'.join(sections)
    shown = len(held) + len(rejected)
    if len(text.encode('utf-8')) > CARRIED_PROMPT_MAX_BYTES:
        # 一覧がなくてもレビューは成立し、再報告が増えるだけなので件数を示して続ける。
        return f'前回までの実行から引き継いだ指摘 {shown} 件は、一覧が上限を超えるため載せていない。', 0
    return text, shown


def prompt_target(directory, run, ledger, iteration, files, reconsider, fixes=(), confirm=False, carried=''):
    target = 'レビュー対象（git 差分では変更行だけ）:\n' + '\n'.join(map(display_path, files)) + '\n'
    if run['mode'] == 'paths':
        target += '\n指定パス:\n' + '\n'.join(map(display_path, run['paths'])) + '\n'
    if run['mode'] != 'paths' or (iteration > 1 and (run['git'] or fixes)):
        patch = b'\n'.join([target_patch(run), *fixes])
        if len(patch) > run['diffBudget']:
            write_atomic(directory / 'target.diff', patch)
            target += '\n差分全文を必ず読む: ' + display_path(str(directory / 'target.diff')) + '\n'
        else:
            target += '\n' + patch.decode('utf-8', 'replace')
    save_json(directory / 'target.json', {'files': files, 'mode': run['mode']})
    if iteration > 1 or confirm:
        target += '\n検討済みのため再報告不要（前提変更で再評価する項目を除く）:\n'
        statuses = ('on_hold',) if confirm else ('rejected', 'on_hold')
        target += prompt_finding_lines(ledger['findings'], statuses, reconsider)
    if confirm:
        rejected = prompt_finding_lines(ledger['findings'], ('rejected',), reconsider)
        if rejected:
            target += '\n' + CONFIRM_REJECTED_HEADING + '\n' + rejected
    if carried:
        target += '\n' + carried
    if iteration > 1:
        target += '\n前回の修正概要:\n' + '\n'.join(
            f"{i['id']} {i['fixSummary']}" for i in ledger['findings']
            if i['status'] == 'fixed' and i.get('fixedIteration') == iteration - 1)
    return target


def general_clis(run):
    clis = ['claude', 'codex']
    # 旧版が作った run.json にはこのキーがないため、版 0（従来のレビュアー構成）として扱う。
    if run.get('reviewerSelectionVersion', 0) == REVIEWER_SELECTION_VERSION and shutil.which('agy'):
        clis.append('agy')
    return [cli for cli in clis if cli not in run['excluded']]


def review_jobs(directory, run, clis, target, decisions=''):
    roles = role_texts()
    common = report_format()
    jobs = []
    specialist_cli = next(cli for cli, models in JOB_MODELS[run['profile']].items() if 'specialist' in models)
    specs = [(cli, 'general') for cli in clis]
    # SKILL.md Step 3 selects no specialist roles when their CLI is excluded or not installed.
    if specialist_cli not in run['excluded'] and shutil.which(specialist_cli):
        specs.extend((specialist_cli, role) for role in run['roles'])
    for cli, role in specs:
        stem = {'claude': 'claude', 'agy': 'agy-general'}.get(cli, 'role-general') if role == 'general' else 'role-' + role
        prompt = directory / (stem + '.prompt.md')
        # 承認できないコマンドを試すと終了コード 0 で回答が空になるため、先に使えるツールを伝える。
        prefix = 'このレビューではシェルコマンドを実行できない。ファイルの読み取りと検索のツールだけを使う。\n\n' if cli == 'agy' else ''
        write_atomic(prompt, prefix + roles[role] + '\n\n' + common + '\n\n' +
                     (decisions + '\n' if decisions else '') + target)
        model_spec = JOB_MODELS[run['profile']][cli]['general' if role == 'general' else 'specialist']
        jobs.append(make_job(cli, cli + '-' + role, model_spec, prompt,
                             directory / (stem + '.md'), run['timeout']))
    return jobs


def invalidate(directory, command):
    for name in DOWNSTREAM[command]:
        path = directory / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def prompts(args, root, run):
    directory = args.directory.resolve()
    iteration = iteration_number(directory)
    ledger = load_ledger(root)
    require(iteration in (ledger['iteration'], ledger['iteration'] + 1), 'invalid iteration transition')
    # 旧版が作った run.json にはこのキーがないため、空配列として扱う。
    confirms = run.get('confirmIterations', [])
    require(not args.confirm or iteration in confirms or len(confirms) < MAX_CONFIRM_REVIEWS,
            f'confirmation review limit {MAX_CONFIRM_REVIEWS} reached')
    if args.roles is not None:
        run['roles'] = role_list(args.roles)
    reconsider = set(args.reconsider.split(',')) if args.reconsider else set()
    require(reconsider <= {i['id'] for i in ledger['findings']}, 'unknown reconsider ID')
    carried = load_carried(root)
    value = load_decisions_reported(root, ledger, run)
    rejected = {i['id'] for i in ledger['findings'] if i['status'] == 'rejected'} if args.confirm else ()
    decisions = bounded_decisions_markdown(value, iteration, reconsider=reconsider,
                                          confirm=args.confirm, rejected=rejected)
    # 2回目以降の ja-review は採用が少なく時間がかかるため、省略時は初回だけ init の設定に従う。
    # ja-review 以外のレビュアーが除外か未導入で 1 つも起動できない実行は、2回目以降にレビュアーなしで
    # 止まらないよう init の設定に従う。
    clis = general_clis(run)
    only_ja_review = not any(shutil.which(cli) for cli in clis)
    ja_default = run['jaReview'] and (iteration == 1 or only_ja_review)
    ja_review = not args.confirm and (ja_default if args.ja_review is None else args.ja_review)
    touched = set()
    files, extra_files, fixes = iteration_files(directory, run, iteration,
                                               touched=touched if carried and carried['findings'] else None)
    carried_text, shown = prompt_carried(Path(run['cwd']), carried, touched)
    if ja_review and 'ja-review' not in run['excluded']:
        ja_decisions = bounded_decisions_markdown(value, iteration, field='理由', reconsider=reconsider)
        cwd = Path(run['cwd'])
        ranges = {}
        try:
            extra_additions, _ = changed_lines(b'\n'.join(fixes).decode('utf-8', 'replace'), additions_only=True)
        except EXPECTED_ERRORS as error:
            raise Failure('reconstructed re-review diff: ' + str(error)) from error
        if run['git'] and head_exists(cwd) and (run['mode'] != 'paths' or iteration > 1):
            # git の差分だけがハンク構文を持ち、untracked の本文は全行を対象にする。
            ranges = {name: set() for name in files}
            diff = scoped_git_diff(run)
            try:
                additions, _ = changed_lines(diff.decode('utf-8', 'replace'), additions_only=True)
            except EXPECTED_ERRORS as error:
                raise Failure('git diff: ' + str(error)) from error
            ranges.update(additions)
            for name, numbers in extra_additions.items():
                ranges.setdefault(name, set()).update(numbers)
            for name in untracked_files(run):
                ranges.pop(name, None)
        elif extra_files:
            ranges = {name: extra_additions.get(name, set()) for name in extra_files}
    # 引き継ぎ・決定事項の検証と範囲計算が済んでから既存の成果物を失効させる。
    invalidate(directory, 'prompts')
    target = prompt_target(directory, run, ledger, iteration, files, reconsider, fixes, args.confirm, carried_text)
    jobs = review_jobs(directory, dict(run, roles=CONFIRM_SPECIALISTS) if args.confirm else run, clis, target, decisions)
    if ja_review and 'ja-review' not in run['excluded']:
        jobs.extend(ja_batches(directory, run, files, ranges, ja_decisions))
    require(jobs, 'no reviewer selected')
    installed = [job for job in jobs if shutil.which(job['cli'])]
    require(installed, 'no installed reviewer selected')
    originals = {root / name: (root / name).read_bytes() for name in (LEDGER_FILE, RUN_FILE)}
    ledger['iteration'] = iteration
    if args.confirm:
        run['confirmIterations'] = sorted({*confirms, iteration})
    result = {'cwd': run['cwd'], 'iteration': iteration, 'confirm': args.confirm, 'reviewers': jobs}
    if carried is not None:
        counts = carried_counts(carried['findings'])
        # jobs には欠席報告のため未導入のジョブも残すので、生成時点で実行できる installed で判定する。
        # ja-review のプロンプトには一覧を載せないため、起動できるのが ja-review だけなら掲載は0件。
        if all(is_ja_review(job) for job in installed):
            shown = 0
        result['carried'] = {'from': carried['from'], **counts, 'shown': shown,
                             'omitted': counts['rejected'] + counts['onHold'] - shown}
    try:
        save_json(root / LEDGER_FILE, validate_ledger(ledger))
        save_json(root / RUN_FILE, run)
        render(root, ledger)
        save_json(directory / 'prompts.json', result)
    except BaseException as error:
        # 生成失敗では確認回数と台帳のイテレーションを進めない。
        restore_state(originals, [], error)
        raise
    return result


def parse_finding(heading, block, ja):
    fields = {}
    for key, value in re.findall(r'^- ([^:\n]+): (.+)$', block, re.M):
        require(key not in fields, 'duplicate report field: ' + key)
        fields[key] = value.strip()
    if ja:
        require(all(nonempty(fields.get(k)) for k in ('分類', '原文', '修正案', '理由')),
                'incomplete ja report')
        positions = [location(heading[2])]
        severity = SEVERITIES[heading[1]]
        problem = fields['原文'] + ' — ' + fields['理由']
    else:
        require(all(nonempty(fields.get(k)) for k in ('ファイル', '問題', '修正案')),
                'incomplete common report')
        first, others = other_locations(fields['ファイル'])
        positions = [location(p) for p in [first, *others]]
        severity, problem = heading[1], fields['問題']
    require(all(line is None or line > 0 for _, line in positions), 'invalid report line')
    return {'severity': severity, 'file': positions[0][0], 'line': positions[0][1],
            'locations': [{'file': p, 'line': n} for p, n in positions],
            'problem': problem, 'suggestion': fields['修正案'], 'raw': heading[0] + block}


def parse_report(text, ja=False):
    text = text.replace('\r\n', '\n').strip()
    empty = '指摘なし' if ja else '問題なし'
    pattern = (r'^### (' + '|'.join(SEVERITIES) + r') (.+)$' if ja else
               r'^### 指摘\d+（重要度: (' + '|'.join(SEVERITIES.values()) + r')）[ \t]*$')
    headings = list(re.finditer(r'^### .+$', text, re.M))
    preface = text[:headings[0].start()] if headings else text
    empty_report = re.search(r'^[ \t]*' + empty + r'[ \t]*[。.]?[ \t]*$', preface, re.M)
    finding_heading = r'^### (?:指摘\d|(?:' + '|'.join(SEVERITIES) + ')(?: |$))'
    has_findings = any(re.match(finding_heading, heading[0]) for heading in headings)
    if empty_report and not has_findings:
        return []
    require(not empty_report, 'contradictory empty report')
    findings, errors = [], []
    for index, raw_heading in enumerate(headings):
        heading = re.fullmatch(pattern, raw_heading[0])
        block = text[raw_heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(text)]
        if heading is None:
            # Summary headings carry no finding; malformed finding headings stay visible.
            if not re.match(finding_heading, raw_heading[0]):
                continue
        try:
            require(heading is not None, 'malformed report heading')
            findings.append(parse_finding(heading, block, ja))
        except Failure as error:
            errors.append({'severity': '不明', 'file': '', 'line': None, 'locations': [],
                           'problem': '解析不能: ' + str(error), 'suggestion': '元出力を確認',
                           'raw': raw_heading[0] + block, 'parseError': str(error)})
    require(findings, errors[0]['parseError'] if errors else 'no valid report')
    return findings + errors


ACTIVE = set()
STOPPING = threading.Event()


def kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def interrupt(signum, frame):
    STOPPING.set()
    for process in tuple(ACTIVE):
        kill_group(process)
    raise KeyboardInterrupt


# exec review cannot combine a diff selector and a role prompt; use ordinary exec.
# Claude -p with permission-mode plan can fail at ExitPlanMode and lose the report.
REVIEW_CLIS = {
    'claude': {'argv': lambda job, final, prompt: [
        'claude', '-p', '--model', job['model'], '--effort', job['effort'], '--tools', 'Read,Glob,Grep'],
        'stdin': True, 'stdout': True, 'prompt_limit': None},
    'codex': {'argv': lambda job, final, prompt: [
        'codex', '-m', job['model'], '-c', 'model_reasoning_effort="' + job['effort'] + '"',
        'exec', '-s', 'read-only', '--skip-git-repo-check', '-o', str(final), '-'],
        'stdin': True, 'stdout': False, 'prompt_limit': None},
    # 差分を含む総合プロンプトは OS の単一引数の上限を超えうるため、非 TTY の標準入力で渡す。
    'agy': {'argv': lambda job, final, prompt: [
        'agy', '--model', job['model'], '--mode', 'plan', '--input-format', 'text',
        # plan モードでも利用者が許可したコマンド・書き込み・MCP は実行されうるため、この起動に限って拒否する。
        # 大きな差分は作業ディレクトリ外の target.diff に保存するため、イテレーションディレクトリの読み取りを許可する。
        '--settings', json.dumps({'permissions': {'deny': ['command(*)', 'write_file(*)', 'mcp(*)'],
                                                  'allow': [f"read_file({Path(job['prompt']).parent})"]}})],
        'stdin': True, 'stdout': True, 'prompt_limit': None},
}
# Invocation copied from ~/.claude/skills/ja-review/SKILL.md, 2026-11-10.
JA_REVIEW_CLI = {'argv': lambda job, final, prompt: [
    'agy', '--model', job['model'], '--mode', 'plan', '-p', prompt.decode('utf-8')],
    'stdin': False, 'stdout': True, 'prompt_limit': JA_BATCH_LIMIT}


def is_ja_review(job):
    return job['source'] == 'ja-review'


def finish_process(process):
    try:
        return process.communicate(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired as error:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream:
                stream.close()
        process.wait(timeout=KILL_WAIT_SECONDS)
        return error.output or b'', error.stderr or b''


def run_process_group(argv, cwd, data, timeout, *, env=None):
    process = None
    code, stdout, stderr, reason = None, b'', b'', None
    try:
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True, env=env)
        ACTIVE.add(process)
        if STOPPING.is_set():
            kill_group(process)
        try:
            stdout, stderr = process.communicate(input=data,
                                                 timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(process)
            stdout, stderr = finish_process(process)
            reason = 'timeout'
        code = process.returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        reason = str(error)
    finally:
        if process:
            ACTIVE.discard(process)
            kill_group(process)
            if process.poll() is None:
                try:
                    finish_process(process)
                except subprocess.TimeoutExpired as error:
                    reason = str(error)
    return code, stdout, stderr, reason


def attempt_path(output, number, suffix):
    return output.with_name(output.stem + f'.attempt-{number}.' + suffix)


def stderr_tail(stderr):
    # agy emits this startup notice even on success; keep other diagnostics.
    return '\n'.join(line for line in stderr.decode('utf-8', 'replace').splitlines()
                     if 'logging before google.Init' not in line)[-STDERR_TAIL_CHARS:]


def review_attempt(job, cwd, output, number):
    final = attempt_path(output, number, 'md')
    final.unlink(missing_ok=True)
    prompt = Path(job['prompt']).read_bytes()
    ja_format = is_ja_review(job)
    adapter = JA_REVIEW_CLI if ja_format else REVIEW_CLIS[job['cli']]
    if adapter['prompt_limit'] is not None:
        require(len(prompt) <= adapter['prompt_limit'], 'ja batch exceeds limit')
    argv = adapter['argv'](job, final, prompt)
    code, stdout, stderr, reason = run_process_group(argv, cwd, prompt if adapter['stdin'] else b'', job['timeout'])
    write_atomic(attempt_path(output, number, 'stdout.log'), stdout)
    stderr_path = attempt_path(output, number, 'stderr.log')
    write_atomic(stderr_path, stderr)
    if adapter['stdout']:
        write_atomic(final, stdout)
    if reason is None:
        if code != 0:
            reason = f'exit {code}'
        else:
            try:
                parse_report(final.read_text(encoding='utf-8'), ja_format)
            except EXPECTED_ERRORS as error:
                reason = str(error)
    return {'number': number, 'exitCode': code, 'reason': reason,
            'output': str(final), 'stderr': str(stderr_path), 'stderrTail': stderr_tail(stderr)}


def hit_usage_limit(job, attempt):
    if job['cli'] != 'codex' or attempt['exitCode'] in (0, None) or attempt['reason'] == 'timeout':
        return False
    # codex は stderr にプロンプトも写すため、差分中の同じ文言と区別できるよう最後の行だけを見る。
    lines = attempt['stderrTail'].rstrip().splitlines()
    return bool(lines) and USAGE_LIMIT_ERROR.match(lines[-1]) is not None


def absent(job, reason, attempts):
    return dict(job, status='absent', reason=reason, attempts=attempts)


def reviewer(job, cwd):
    output = Path(job['output'])
    attempts = []
    try:
        output.unlink(missing_ok=True)
    except EXPECTED_ERRORS as error:
        return absent(job, str(error), attempts)
    if not shutil.which(job['cli']):
        return absent(job, 'not installed', attempts)
    if job['cli'] not in REVIEW_CLIS:
        return absent(job, 'unsupported CLI', attempts)
    for number in range(1, MAX_ATTEMPTS + 1):
        require(not STOPPING.is_set(), 'review interrupted')
        try:
            attempt = review_attempt(job, cwd, output, number)
            attempts.append(attempt)
            reason = attempt['reason']
            final = Path(attempt['output'])
            if reason is None:
                data = final.read_bytes()
                write_atomic(output, data)
                return dict(job, status='success', attempts=attempts, outputHash=digest(data))
            if hit_usage_limit(job, attempt):
                return absent(job, USAGE_LIMIT_REASON, attempts)
        except EXPECTED_ERRORS as error:
            return absent(job, str(error), attempts)
    return absent(job, reason, attempts)


def reviewer_with_substitute(job, cwd, excluded):
    if job['cli'] != 'codex':
        return [reviewer(job, cwd)]
    source = SUBSTITUTE_CLI + '-for-' + job['source']
    output = Path(job['output']).with_name(source + '.md')
    # 枠が戻った後の再実行で、前回の代役の出力を今回の結果と取り違えないようにする。
    try:
        output.unlink(missing_ok=True)
    except EXPECTED_ERRORS as error:
        return [absent(job, str(error), [])]
    result = reviewer(job, cwd)
    if result.get('reason') != USAGE_LIMIT_REASON or SUBSTITUTE_CLI in excluded:
        return [result]
    substitute = make_job(SUBSTITUTE_CLI, source, SUBSTITUTE_MODEL, job['prompt'], output, job['timeout'])
    return [result, reviewer(dict(substitute, substituteFor=job['source']), cwd)]


def reviewer_outcomes(results):
    sources = {job['source'] for job in results}
    absent = sorted(source for source in sources if not any(
        job['status'] == 'success' for job in results if job['source'] == source))
    failed_batches = [{'output': job['output'], 'reason': job.get('reason'),
                       'attempts': job.get('attempts', [])} for job in results
                      if is_ja_review(job) and job['status'] != 'success']
    substitutes = {job['substituteFor']: job['source'] for job in results if 'substituteFor' in job}
    return {'absent': absent, 'failedBatches': failed_batches, 'substitutes': substitutes}


def review(args, root, run):
    directory = args.directory.resolve()
    plan = load_review_state(directory, 'prompts.json')
    require(plan['reviewers'], 'no reviewers')
    invalidate(directory, 'review')
    with ThreadPoolExecutor(max_workers=min(len(plan['reviewers']), MAX_PARALLEL)) as executor:
        groups = list(executor.map(lambda job: reviewer_with_substitute(job, plan['cwd'], run['excluded']),
                                   plan['reviewers']))
    results = [result for group in groups for result in group]
    result = dict(reviewer_outcomes(results), reviewers=results,
                  success=any(j['status'] == 'success' for j in results))
    save_json(directory / 'review.json', result)
    require(result['success'], 'all reviewers failed')
    return result


def aggregate_flags(flags):
    if True in flags:
        return True
    if not flags or None in flags:
        return None
    return False


def collect(args, root, run):
    directory = args.directory.resolve()
    results = load_review_state(directory, 'review.json')['reviewers']
    require(any(j['status'] == 'success' for j in results), 'no successful reviews')
    invalidate(directory, 'collect')
    iteration = iteration_number(directory)
    previous_valid = False
    changes, binary = {}, set()
    if iteration > 1:
        previous = iteration_dir(directory.parent, iteration - 1)
        try:
            valid_diff(previous)
            # read_text の改行変換で単独の CR が行区切りになるのを避ける。
            changes, binary = changed_lines((previous / FIX_DIFF_FILE).read_bytes().decode('utf-8', errors='replace'))
            previous_valid = True
        except EXPECTED_ERRORS:
            # A failed regeneration cannot supply reliable proximity information.
            pass
    items = []
    for job in results:
        if job['status'] != 'success':
            continue
        output = Path(job['output'])
        require(nonempty(job.get('outputHash')), 'missing review output hash')
        require(digest(output.read_bytes()) == job['outputHash'], 'review output changed after completion')
        for finding in parse_report(output.read_text(encoding='utf-8'), is_ja_review(job)):
            flags = []
            for pos in finding['locations']:
                unknown = not previous_valid or pos['line'] is None or \
                    pos['file'] in binary
                near = None if unknown else any(abs(pos['line'] - line) <= NEAR_FIX_LINES
                                                for line in changes.get(pos['file'], set()))
                pos['nearPreviousFix'] = near
                flags.append(near)
            finding.update(source=job['source'], output=str(output),
                           nearPreviousFix=aggregate_flags(flags))
            items.append(finding)
    items.sort(key=lambda i: (i['file'], i['line'] is None, i['line'] or 0, i['source']))
    result = dict(reviewer_outcomes(results), findings=items)
    lines = []
    for item in items:
        mark = {True: '近傍', None: '判定不能', False: '近傍外'}[item['nearPreviousFix']]
        positions = ', '.join(display_path(p['file']) + ':' + (str(p['line']) if p['line'] else '-')
                              for p in item['locations'])
        lines.append(f"- [{mark}] [{item['severity']}] {positions} ({item['source']}) "
                     f"{item['problem']} → {item['suggestion']}\n  出力: {display_path(item['output'])}")
    write_atomic(directory / 'collected.md', '\n'.join(lines) + '\n')
    save_json(directory / 'collected.json', result)
    return result


def task(args, root, run):
    directory = args.directory.resolve()
    run['taskSequence'] += 1
    run['tasks'][directory.name] = {'sequence': run['taskSequence'], 'hash': None}
    save_json(root / RUN_FILE, run)
    (directory / 'task.json').unlink(missing_ok=True)
    completion = directory / FIXDIFF_FILE
    if completion.exists():
        load_fixdiff_state(directory)
        completion.unlink()
    data = args.input.read_bytes()
    require(data.strip(), 'empty delegation task')
    write_atomic(directory / 'fix-task.md', data)
    entry = {'sequence': run['taskSequence'], 'hash': digest(data)}
    run['tasks'][directory.name] = entry
    save_json(directory / 'task.json', entry)
    save_json(root / RUN_FILE, run)
    return entry


def load_fixdiff_state(directory):
    state = read_json(directory / FIXDIFF_FILE)
    require(isinstance(state, dict) and {'mode', 'diffHash', 'empty', 'state', 'afterCheck', 'changed'} <= state.keys()
            and isinstance(state['state'], dict) and state['mode'] in ('tree', 'copy')
            and all(type(state[key]) is bool for key in ('empty', 'afterCheck', 'changed'))
            and nonempty(state['diffHash']), 'invalid fixdiff state')
    if state['mode'] == 'tree':
        require(isinstance(state['state'].get('tree'), str) and
                re.fullmatch(TREE_ID, state['state']['tree']), 'invalid fixdiff tree')
    else:
        require(isinstance(state['state'].get('files'), dict) and
                nonempty(state['state'].get('diffHash')), 'invalid fixdiff state')
    return state


def valid_diff(directory, *, touched=None):
    state = load_fixdiff_state(directory)
    require(state['mode'] == saved_mode(directory), 'diff mode changed')
    patch = (directory / FIX_DIFF_FILE).read_bytes()
    require(digest(patch) == state['diffHash'], 'diff changed after generation')
    if state['mode'] == 'tree':
        require((directory / 'after.tree').read_text(encoding='utf-8').strip() == state['state']['tree'], 'after tree changed')
    if touched is not None:
        # 後の回で元に戻ったファイルも除外するため、累積差分ではなく各回の修正 diff から拾う。
        touched.update(Path(name) for name, _, _ in
                       diff_lines(patch.decode('utf-8', 'surrogateescape'), git_headers=True))
    return state


def not_performed(reason, **extra):
    return dict(status='not_performed', reason=reason, **extra)


def process_fields(result):
    return {'exitCode': result.returncode, 'stdout': result.stdout.decode('utf-8', 'replace'),
            'stderr': result.stderr.decode('utf-8', 'replace')}


def guard_command(argv, cwd, directory, name):
    code, stdout, stderr, reason = run_process_group(argv, cwd, None, GUARD_TIMEOUT)
    write_atomic(directory / (name + '.stdout.log'), stdout)
    write_atomic(directory / (name + '.stderr.log'), stderr)
    return completed_process(argv, GUARD_TIMEOUT, code, stdout, stderr, reason)


def rules(args, root, run):
    directory = args.directory.resolve()
    (directory / 'rules.json').unlink(missing_ok=True)
    try:
        state = valid_diff(directory)
        require(state['mode'] == 'tree', 'copy mode')
        require(not state['empty'], 'empty fix diff')
        require(shutil.which('jev-guard'), 'jev-guard not installed')
        entry = read_json(directory / 'task.json')
        require(isinstance(entry, dict) and {'sequence', 'hash'} <= entry.keys(),
                'invalid delegation task')
        require(entry == run['tasks'].get(directory.name) and
                entry['sequence'] == run['taskSequence'] and entry['hash'] and
                digest((directory / 'fix-task.md').read_bytes()) == entry['hash'],
                'stale delegation task')
        result = guard_command(['jev-guard', 'rules', '--diff', str(directory / FIX_DIFF_FILE),
                                '--task', str(directory / 'fix-task.md')], run['cwd'], directory, 'rules')
        output = {'status': RULES_STATUSES['clear'] if result.returncode == 0 else
                  RULES_STATUSES['candidates'] if result.returncode == EXIT_CANDIDATES else
                  RULES_STATUSES['error'], **process_fields(result)}
    except EXPECTED_ERRORS as error:
        output = not_performed(str(error))
    save_json(directory / 'rules.json', output)
    return output


def is_probability(number):
    return type(number) in (int, float) and 0 <= number <= 1


def validate_probabilities(value):
    for key in ('confidence', 'probability'):
        if key in value:
            number = value[key]
            require(number is None or is_probability(number),
                    'invalid ' + key)


def optional_str(obj, key, label):
    require(key not in obj or isinstance(obj[key], str), 'invalid ' + label)


def is_id_list(value):
    return isinstance(value, list) and all(nonempty(i) for i in value)


def validate_verdict(value):
    require(isinstance(value, dict), 'gate JSON must be object')
    require(value.get('verdict') in ('needed', 'skippable') and nonempty(value.get('verdictId')),
            'invalid gate verdict or ID')
    require(isinstance(value.get('findings'), list) and isinstance(value.get('sections'), list)
            and isinstance(value.get('newRisk'), dict), 'invalid gate arrays or newRisk')
    for finding in value['findings']:
        require(isinstance(finding, dict) and nonempty(finding.get('id')) and 'resolved' in finding
                and (finding['resolved'] is None or type(finding['resolved']) is bool),
                'invalid finding verdict')
        validate_probabilities(finding)
        optional_str(finding, 'rationale', 'finding rationale')
    risk = value['newRisk']
    validate_probabilities(risk)
    require('value' in risk and (risk['value'] is None or type(risk['value']) is bool), 'invalid newRisk')
    optional_str(risk, 'rationale', 'newRisk rationale')
    for section in value['sections']:
        require(isinstance(section, dict) and nonempty(section.get('path')), 'invalid section')
        for key in ('findingIds', 'ownedFindingIds'):
            require(key not in section or is_id_list(section[key]), 'invalid section ' + key)
        optional_str(section, 'error', 'section error')
        if 'newRiskProbability' in section:
            probability = section['newRiskProbability']
            require(is_probability(probability),
                    'invalid section risk probability')
        optional_str(section, 'newRiskRationale', 'section rationale')
    if 'rechecks' in value:
        require(isinstance(value['rechecks'], list), 'invalid rechecks')
        for recheck in value['rechecks']:
            require(isinstance(recheck, dict) and is_id_list(recheck.get('findingIds')), 'invalid recheck evidence')
    # jev-guard は入力した指摘をすべて findings[] に載せるので、未対応の ID はそこに重複なく含まれる。
    unmatched = value.get('unmatchedFindings', [])
    require(is_id_list(unmatched) and len(set(unmatched)) == len(unmatched) and
            set(unmatched) <= {finding['id'] for finding in value['findings']}, 'invalid unmatchedFindings')
    key = 'reason' if value['verdict'] == 'needed' else 'reviewPrompt'
    require(nonempty(value.get(key)), 'missing gate ' + key)
    return value


def low_confidence_evidence(value, probability_key='probability'):
    probability = value.get(probability_key)
    # 指摘と newRisk は probability から算出した値を優先し、数値がなければ confidence を使う。
    # 区画は newRiskProbability から算出し、confidence は使わない。
    # jev-guard は区画に confidence を出さず、判定は確率から求めた確信度で行うため。
    confidence = value.get('confidence') if probability_key == 'probability' else None
    if probability is not None:
        # jev-guard は表示用の小数2桁ではなく、小数9桁の確信度で下限を判定する。
        confidence = round(abs(probability - .5) * 2, 9)
    return {'confidence': confidence} if confidence is not None and confidence < GATE_MIN_CONFIDENCE else {}


# 判定理由ごとに、その理由を表す根拠の種類。low_confidence は種類によらず confidence の付いた根拠を求める。
REASON_GROUND_KINDS = {'fix_not_resolved': ('finding', 'unmatched'), 'new_risk': ('newRisk', 'section')}


def evaluate_verdict(verdict):
    low_confidence = verdict.get('reason') == 'low_confidence'
    unmatched = verdict.get('unmatchedFindings', [])
    # 未対応があると jev-guard は確信度不足より先に fix_not_resolved を返し、再判定もしない。
    # 隠れた確信度不足を確かめずに覆さないよう、確信度の根拠と担当区画の検査を同じく適用する。
    confidence_checked = low_confidence or (verdict.get('reason') == 'fix_not_resolved' and bool(unmatched))
    eligible = verdict['verdict'] == 'needed' and \
        verdict['reason'] in ('fix_not_resolved', 'new_risk', 'low_confidence') and \
        all('error' not in s for s in verdict['sections']) and \
        all(type(f['resolved']) is bool or f['id'] in unmatched for f in verdict['findings'])
    # 未対応で判定されなかった指摘は、kind: unmatched の反証対象として扱う。
    judged = [f for f in verdict['findings'] if type(f['resolved']) is bool]
    grounds = []
    for finding in verdict['findings']:
        evidence = low_confidence_evidence(finding) if confidence_checked else {}
        if finding['resolved'] is False or evidence:
            grounds.append({'kind': 'finding', 'id': finding['id'], 'rationale': finding.get('rationale'),
                'rechecks': [r for r in verdict.get('rechecks', []) if finding['id'] in r.get('findingIds', [])],
                **evidence})
    # 位置に一意に対応する区画がない指摘は、解消と判定されていても jev-guard が needed にするため根拠に出す。
    grounds.extend({'kind': 'unmatched', 'id': fid, 'rationale': None} for fid in unmatched)
    risk = verdict['newRisk']
    evidence = low_confidence_evidence(risk) if confidence_checked else {}
    if risk['value'] is True or evidence:
        grounds.append({'kind': 'newRisk', 'rationale': risk.get('rationale'), **evidence})
    for section in verdict['sections']:
        evidence = low_confidence_evidence(section, 'newRiskProbability') if confidence_checked else {}
        if section.get('newRiskProbability', 0) >= SECTION_RISK_THRESHOLD or evidence:
            grounds.append({'kind': 'section', 'path': section['path'],
                            'rationale': section.get('newRiskRationale'), **evidence})
    if confidence_checked:
        sections = verdict['sections']
        if not sections:
            # 区画がなければ、判定済みの指摘の担当区画を確かめられない。
            eligible = eligible and not judged
        elif all('ownedFindingIds' in s for s in sections):
            # 解消は担当区画 1 か所で尋ねる。担当区画がない・複数ある判定済みの指摘は、判定の根拠を確かめられない。
            counts = Counter(fid for section in sections for fid in set(section['ownedFindingIds']))
            eligible = eligible and all(counts[finding['id']] == 1 for finding in judged)
        else:
            # ownedFindingIds のない区画がある（古い jev-guard）と、どの区画で尋ねたか分からず、
            # 複数区画に載る指摘は確かめられない。
            counts = Counter(fid for section in sections for fid in set(section.get('findingIds', [])))
            eligible = eligible and all(count == 1 for count in counts.values())
    # needed の理由を特定できないまま反証の手順に進めないよう、判定理由に対応する根拠を求める。
    if low_confidence:
        eligible = eligible and any('confidence' in ground for ground in grounds)
    elif verdict.get('reason') in REASON_GROUND_KINDS:
        kinds = REASON_GROUND_KINDS[verdict['reason']]
        eligible = eligible and any(ground['kind'] in kinds for ground in grounds)
    return {'status': 'evaluated', 'verdict': verdict, 'overruleEligible': eligible,
            'grounds': grounds, 'next': NEXT['caller_decision']}


def diff_stats(patch):
    counts = Counter(kind for _, _, kind in diff_lines(patch))
    return {'additions': counts['+'], 'deletions': counts['-'], 'empty': not patch}


def rules_candidates(output):
    try:
        value = parse_json(output)
    except EXPECTED_ERRORS:
        # rules は非 JSON 出力も保存するため jev-guard の末尾要約を読む。形式変更時は None。
        match = re.search(r'^違反候補 (\d+) 件 / \d+ ファイル、判定不能 \d+ 件\s*\Z', output, re.M)
        return int(match[1]) if match else None
    summary = value.get('summary') if isinstance(value, dict) else None
    count = summary.get('violations') if isinstance(summary, dict) else None
    return count if type(count) is int and count >= 0 else None


def ledger_counts(ledger):
    return {state: sum(i['status'] == state for i in ledger['findings']) for state in STATES}


def load_carried_stats(root, directory, prompts):
    carried = load_carried(root)
    # prompts.json がないか、旧版が作った prompts.json に carried がない場合は、
    # 現在の carried.json から状態別件数だけを取り、掲載・非掲載は不明として扱う。
    if 'carried' not in prompts:
        if carried is None:
            return None
        return {'from': carried['from'], **carried_counts(carried['findings']), 'shown': None, 'omitted': None}
    require(carried is not None, display_path(str(root / CARRIED_FILE)) + ': carried file not found')
    record = prompts['carried']
    counts = ('rejected', 'onHold', 'shown', 'omitted')
    # mr carried remove で現在の件数が変わっても、統計には生成時点の件数を残す。
    require(isinstance(record, dict) and record.get('from') == carried['from'] and
            all(type(record.get(key)) is int and record[key] >= 0 for key in counts) and
            record['rejected'] + record['onHold'] == record['shown'] + record['omitted'],
            display_path(str(directory / 'prompts.json')) + ': invalid carried stats')
    return {key: record[key] for key in ('from', *counts)}


def run_stats(root, directory, run, output):
    iteration = iteration_number(directory)
    result = dict(reviewId=root.name, cwd=run['cwd'], mode=run['mode'], profile=run['profile'],
                  iteration=iteration, recordedAt=datetime.now(timezone.utc).isoformat(),
                  collected=None, fixDiff=None, rules=None)
    path = root / LEDGER_FILE
    try:
        ledger = load_ledger(root)
        path = root / DECISIONS_FILE
        decisions = load_decisions(root, ledger, run)
    except EXPECTED_ERRORS as error:
        raise Failure(display_path(str(path)) + ': ' + str(error)) from error
    values = {}
    for key, path in [('prompts', directory / 'prompts.json'),
                      ('collected', directory / 'collected.json'), ('rules', directory / 'rules.json')]:
        # 壊れたリンクも、不存在として黙って落とさず読み取り失敗にする。
        values[key] = None
        try:
            if path.exists() or path.is_symlink():
                values[key] = read_json(path)
                require(isinstance(values[key], dict), 'invalid stats artifact: ' + path.name)
            if key == 'prompts':
                result['confirm'] = prompt_confirm(values[key]) if values[key] is not None else False
        except EXPECTED_ERRORS as error:
            raise Failure(display_path(str(path)) + ': ' + str(error)) from error
    collected = values['collected']
    if collected is not None:
        findings = collected.get('findings')
        require(isinstance(findings, list) and all(isinstance(i, dict) and nonempty(i.get('source')) and
                'nearPreviousFix' in i and (i['nearPreviousFix'] is None or type(i['nearPreviousFix']) is bool)
                for i in findings), 'invalid collected findings')
        # 旧版が作った collected.json にはこのキーがないため、代役なしとして扱う。
        substitutes = collected.get('substitutes', {})
        require(isinstance(substitutes, dict) and
                all(nonempty(k) and nonempty(v) for k, v in substitutes.items()),
                'invalid collected substitutes')
        result['collected'] = dict(total=len(findings), near=sum(i['nearPreviousFix'] is True for i in findings),
                                  outside=sum(i['nearPreviousFix'] is False for i in findings),
                                  unknown=sum(i['nearPreviousFix'] is None for i in findings),
                                  bySource=dict(Counter(i['source'] for i in findings)),
                                  substitutes=substitutes)
    result['ledger'] = ledger_counts(ledger)
    result['ledger']['fixedThisIteration'] = sum(i.get('fixedIteration') == iteration for i in ledger['findings'])
    carried = load_carried_stats(root, directory, values['prompts'] or {})
    local_decisions = decisions['decisions']
    # carried が null の回は carried.decisions に数える先がないため、引き継いだ決定も decisions に残す。
    if carried is not None:
        carried['decisions'] = sum('carried' in i.get('sources', []) for i in local_decisions)
        # 常設と併合した決定は今回の常設にも由来するため、両方に1件ずつ数える。
        local_decisions = [i for i in local_decisions if i.get('sources') != ['carried']]
    result['carried'] = carried
    result['decisions'] = {kind: sum(i['type'] == kind for i in local_decisions) for kind in DECISION_TYPES}
    result['decisions']['withSources'] = sum(bool(i.get('sources')) for i in local_decisions)
    rules = values['rules']
    if rules is not None:
        require(isinstance(rules.get('status'), str) and rules['status'] in
                RULES_STATUSES and
                ('stdout' not in rules or isinstance(rules['stdout'], str)), 'invalid rules stats')
        result['rules'] = dict(status=rules['status'], candidates=rules_candidates(rules.get('stdout', '')))
    path = directory / FIX_DIFF_FILE
    if path.exists() or path.is_symlink():
        try:
            # read_text の改行変換で単独の CR が行区切りになるのを避ける。
            result['fixDiff'] = diff_stats(path.read_bytes().decode('utf-8', errors='replace'))
        except EXPECTED_ERRORS as error:
            raise Failure(display_path(str(path)) + ': ' + str(error)) from error
    verdict = output.get('verdict', {})
    require('oversized' not in verdict or type(verdict['oversized']) is bool, 'invalid verdict oversized')
    result['gate'] = {key: output.get(key) for key in ('status', 'next', 'reason')}
    result['gate'].update(verdict=verdict.get('verdict'), verdictReason=verdict.get('reason'),
                          oversized=verdict.get('oversized'))
    return result


def save_gate(root, directory, run, output):
    if os.environ.get('MR_NO_STATS') != '1':
        try:
            record = run_stats(root, directory, run, output)
            data_home = xdg_home('XDG_DATA_HOME', '.local/share')
            require(data_home is not None, 'cannot resolve an absolute home directory for stats')
            path = data_home / 'multi-review/runs.jsonl'
            data = (json.dumps(record, separators=(',', ':')) + '\n').encode('utf-8')
            path.parent.mkdir(parents=True, exist_ok=True)
            # 並行するレビューの行が混ざらないよう、置換やロックを使わず O_APPEND で1回書く。
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                require(os.write(fd, data) == len(data), 'short stats write')
            finally:
                os.close(fd)
            output['statsPath'] = str(path)
        except EXPECTED_ERRORS as error:
            output['statsError'] = str(error)
    save_json(directory / 'gate.json', output)
    return output


def gate(args, root, run):
    directory = args.directory.resolve()
    (directory / 'gate.json').unlink(missing_ok=True)
    try:
        state = valid_diff(directory)
    except EXPECTED_ERRORS as error:
        output = not_performed(str(error), next=NEXT['abort'])
        return save_gate(root, directory, run, output)
    try:
        ledger = load_ledger(root)
        if state['mode'] == 'tree' and state['empty']:
            output = not_performed('empty fix diff', next=NEXT['finish'])
        elif ledger['iteration'] >= MAX_ITERATIONS:
            output = not_performed('iteration limit', next=NEXT['limit'])
        elif state['mode'] == 'copy':
            output = not_performed('copy mode', next=NEXT['rereview'])
        elif not shutil.which('jev-guard'):
            output = not_performed('jev-guard not installed', next=NEXT['rereview'])
        else:
            result = guard_command(['jev-guard', 'rereview', '--provider', 'claude', '--findings',
                                    str(root / LEDGER_FILE), '--diff', str(directory / FIX_DIFF_FILE),
                                    '--base-summary', run['baseSummary'],
                                    '--min-confidence', str(GATE_MIN_CONFIDENCE)],
                                   run['cwd'], directory, 'gate')
            if result.returncode == EXIT_AWAITING:
                output = {'status': STATUS_AWAITING, 'exitCode': EXIT_AWAITING,
                          'reason': 'api key missing', 'next': NEXT['awaiting_instruction'],
                          'stderr': result.stderr.decode('utf-8', 'replace')}
            elif result.returncode != 0:
                output = {'status': 'error', 'reason': 'jev-guard failed',
                          'next': NEXT['rereview'], **process_fields(result)}
            else:
                verdict = validate_verdict(parse_json(result.stdout.decode('utf-8')))
                output = evaluate_verdict(verdict)
    except EXPECTED_ERRORS as error:
        output = not_performed(str(error), next=NEXT['rereview'])
    return save_gate(root, directory, run, output)


def inventory_entry(name, node):
    return {'name': name, 'line': node.lineno,
            'endLine': node.end_lineno or node.lineno}


class PythonInventory(ast.NodeVisitor):
    def __init__(self, source):
        self.source_lines = source.encode('utf-8').splitlines(keepends=True)
        self.scope = []
        self.result = {'variables': [], 'declarations': [], 'literals': []}
        self.docstrings = set()

    def expression(self, node):
        # AST の列位置は UTF-8 のバイト単位。全文の行分割は初期化時の一度だけにする。
        lines = self.source_lines[node.lineno - 1:node.end_lineno]
        if len(lines) == 1:
            segment = lines[0][node.col_offset:node.end_col_offset]
        else:
            segment = b''.join([lines[0][node.col_offset:], *lines[1:-1], lines[-1][:node.end_col_offset]])
        return segment.decode('utf-8') or ast.unparse(node)

    def visit_Module(self, node):
        self.body(node.body)

    def body(self, statements):
        if statements and isinstance(statements[0], ast.Expr) and isinstance(statements[0].value, ast.Constant):
            if isinstance(statements[0].value.value, str):
                self.docstrings.add(id(statements[0].value))
        for statement in statements:
            self.visit(statement)

    def declaration(self, node, signature):
        name = '.'.join([*self.scope, node.name])
        entry = inventory_entry(name, node)
        entry['signature'] = signature
        self.result['declarations'].append(entry)
        self.scope.append(node.name)
        self.body(node.body)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        header = ast.FunctionDef(name=node.name, args=node.args, body=[ast.Pass()],
                                 decorator_list=[], returns=node.returns, type_comment=None)
        header.lineno = node.lineno
        if hasattr(node, 'type_params'):
            header.type_params = node.type_params
        signature = ast.unparse(header).rsplit('\n', 1)[0]
        if isinstance(node, ast.AsyncFunctionDef):
            signature = 'async ' + signature
        for default in [*node.args.defaults, *node.args.kw_defaults]:
            if default is not None:
                self.visit(default)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.declaration(node, signature)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        bases = [self.expression(base) for base in node.bases]
        bases.extend(ast.unparse(keyword) for keyword in node.keywords)
        parameters = getattr(node, 'type_params', [])
        signature = 'class ' + node.name + ('[' + ', '.join(map(ast.unparse, parameters)) + ']' if parameters else '')
        signature += '(' + ', '.join(bases) + ')' if bases else ''
        for expression in [*node.bases, *node.decorator_list, *(keyword.value for keyword in node.keywords)]:
            self.visit(expression)
        self.declaration(node, signature)

    def assignment(self, node, targets, value):
        if not self.scope:
            pending = list(reversed(targets))
            while pending:
                part = pending.pop()
                if isinstance(part, ast.Name):
                    self.result['variables'].append(dict(inventory_entry(part.id, node),
                        value=self.expression(value) if value is not None else NO_VALUE_MARK))
                elif isinstance(part, (ast.Tuple, ast.List)):
                    pending.extend(reversed(part.elts))
                elif isinstance(part, ast.Starred):
                    pending.append(part.value)
        for target in targets:
            self.visit(target)
        if value is not None:
            self.visit(value)

    def visit_Assign(self, node):
        self.assignment(node, node.targets, node.value)

    def visit_AnnAssign(self, node):
        self.assignment(node, [node.target], node.value)

    def visit_JoinedStr(self, node):
        if all(isinstance(value, ast.Constant) for value in node.values):
            self.literal(''.join(value.value for value in node.values), node.lineno)
            return
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                self.visit(value)

    def visit_FormattedValue(self, node):
        self.visit(node.value)
        if node.format_spec:
            for value in node.format_spec.values:
                if isinstance(value, ast.FormattedValue):
                    self.visit(value)

    def visit_TypeAlias(self, node):
        self.result['declarations'].append(dict(inventory_entry(
            '.'.join([*self.scope, node.name.id]), node), signature=self.expression(node)))

    def visit_UnaryOp(self, node):
        if isinstance(node.op, (ast.USub, ast.UAdd)) and isinstance(node.operand, ast.Constant) and \
                type(node.operand.value) in (int, float):
            value = node.operand.value * (-1 if isinstance(node.op, ast.USub) else 1)
            raw = ('-' if isinstance(node.op, ast.USub) else '') + self.expression(node.operand)
            self.literal(value, node.lineno, raw)
        else:
            self.generic_visit(node)

    def literal(self, value, line, raw=None):
        kind = {str: 'string', int: 'number', float: 'number'}.get(type(value))
        if kind:
            self.result['literals'].append({'kind': kind, 'value': (raw if raw is not None else str(value)), 'line': line})

    def visit_Constant(self, node):
        if id(node) not in self.docstrings:
            raw = self.expression(node) if type(node.value) in (int, float) else None
            self.literal(node.value, node.lineno, raw)


def python_inventory(data):
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    try:
        source = data.decode(encoding)
    except LookupError as error:
        # 宣言されたコーデックがテキスト用でない場合だけ解析失敗へ変換する。
        raise Failure(str(error)) from error
    visitor = PythonInventory(source)
    visitor.visit(ast.parse(source))
    return visitor.result


def validate_inventory(value):
    require(isinstance(value, dict) and set(value) == {'variables', 'declarations', 'literals'},
            'invalid inventory response')
    for kind, entries in value.items():
        require(isinstance(entries, list), 'invalid inventory entries')
        for entry in entries:
            require(isinstance(entry, dict) and positive_int(entry.get('line')), 'invalid inventory line')
            if kind == 'literals':
                require(entry.get('kind') in ('string', 'quoted-string', 'number', 'bigint') and
                        isinstance(entry.get('value'), str), 'invalid inventory literal')
            else:
                require(nonempty(entry.get('name')) and
                        isinstance(entry.get('value' if kind == 'variables' else 'signature'), str) and
                        positive_int(entry.get('endLine')) and entry['endLine'] >= entry['line'],
                        'invalid inventory declaration')
    return value


def inventory_number(raw):
    raw = raw.replace('_', '').lower()
    decimal_integer = re.fullmatch(r'[+-]?[0-9]+n?', raw)
    if raw.endswith('n'):
        return 'bigint', int(raw[:-1], 0) if 'x' in raw or 'o' in raw or 'b' in raw else (int(Decimal(raw[:-1])) if decimal_integer else int(raw[:-1]))
    if 'p' in raw and 'x' in raw:
        significand, exponent = raw.split('p')
        exponent = int(exponent)
        require(abs(exponent) <= INVENTORY_MAX_EXPONENT, 'numeric exponent exceeds inventory limit')
        decimals = len(significand.split('.')[1]) if '.' in significand else 0
        numerator = int(significand.replace('.', ''), 16)
        return 'float', Fraction(numerator, 16 ** decimals) * Fraction(2) ** exponent
    if any(base in raw for base in ('0x', '0o', '0b')):
        return 'integer', int(raw, 0)
    if '.' in raw or 'e' in raw:
        require('e' not in raw or abs(int(raw.split('e')[1])) <= INVENTORY_MAX_EXPONENT,
                'numeric exponent exceeds inventory limit')
        return 'float', Fraction(Decimal(raw))
    # Go の旧式の8進表記も扱う。
    unsigned = raw.lstrip('+-')
    if len(unsigned) > 1 and unsigned.startswith('0') and all(char in '01234567' for char in unsigned):
        return 'integer', int(raw, 8)
    return 'integer', int(Decimal(raw)) if decimal_integer else int(raw)


def inventory_duplicates(literals):
    grouped = {}
    for literal in literals:
        kind, value = literal['kind'], literal['value']
        if kind in ('string', 'quoted-string'):
            if not value.strip():
                continue
            key = kind, value
            display = json.dumps(value, ensure_ascii=False) if kind == 'string' else value
        else:
            try:
                number_kind, number = inventory_number(value)
            except (ValueError, ZeroDivisionError, OverflowError, InvalidOperation) as error:
                raise Failure('invalid numeric literal: ' + value) from error
            require((kind == 'bigint') == (number_kind == 'bigint'), 'invalid bigint literal')
            if number in (-1, 0, 1):
                continue
            key = ('bigint' if kind == 'bigint' else number_kind), number
            display = value
        if key not in grouped:
            grouped[key] = {'value': display, 'lines': []}
        grouped[key]['lines'].append(literal['line'])
    return [entry for entry in grouped.values() if len(entry['lines']) >= 2]


def inventory_display(value, limit):
    value = display_path(value)
    if len(value) > limit:
        value = value[:limit - 1] + '…'
    return value


def inventory_code_block(rows):
    # 内容のバッククォート列より長くし、ソース中の記号や改行を保つ。
    longest = max((len(run) for row in rows for run in re.findall(r'`+', row)), default=0)
    fence = '`' * max(len('```'), longest + 1)
    return [fence, *rows, fence]


def inventory_markdown(parsed, result, max_bytes):
    labels = ('モジュール変数', '関数・メソッド・型', '重複リテラル')
    selected = {}
    candidates = [[], [], []]
    entry_counts = {}
    total = 0
    for name, analysis in parsed.items():
        points = analysis['positions']

        def distance(entry):
            return min((max(entry['line'] - point, point - entry['endLine'], 0)
                        for point in points if point is not None), default=math.inf)

        groups = (analysis['variables'], analysis['declarations'], inventory_duplicates(analysis['literals']))
        entry_counts[name] = tuple(map(len, groups))
        for index, entries in enumerate(groups):
            for entry in entries:
                if index == 2:
                    counts = Counter(entry['lines'])
                    locations = [f'L{line}' + (f'×{count}' if count > 1 else '')
                                 for line, count in sorted(counts.items())]
                    shown = locations[:INVENTORY_LOCATION_LINES]
                    suffix = f' …（出現行を{len(locations) - len(shown)}行省略）' if len(shown) < len(locations) else ''
                    value = inventory_display(entry['value'], INVENTORY_VALUE_CHARS)
                    shortened = value != display_path(entry['value']) or len(shown) < len(locations)
                    text = (value +
                            f" — {len(entry['lines'])}回: " + ', '.join(shown) + suffix)
                    rank = (-len(entry['lines']), name, min(entry['lines']), entry['value'])
                else:
                    field, limit = ('value', INVENTORY_VALUE_CHARS) if index == 0 else ('signature', INVENTORY_SIGNATURE_CHARS)
                    display_name = inventory_display(entry['name'], INVENTORY_SIGNATURE_CHARS)
                    value = inventory_display(entry[field], limit)
                    shortened = display_name != display_path(entry['name']) or value != display_path(entry[field])
                    text = display_name + (' = ' if index == 0 else ': ')
                    text += value + f" — L{entry['line']}"
                    rank = (distance(entry if index == 1 else dict(entry, endLine=entry['line'])), name, entry['line'], entry['name'])
                # 囲みの伸長分も含めて、候補追加時のバイト数を定数時間で計算する。
                fence = max((len(run) + 1 for run in re.findall(r'`+', text)), default=len('```'))
                candidates[index].append((rank, name, text, shortened, len(text.encode('utf-8')) + 1, fence))
                total += 1
    for group in candidates:
        group.sort()

    headers = {}
    header_shortened = {}
    for name in parsed:
        # 引用で空白・制御文字を保存し、ファイル見出しが改行で壊れるのを防ぐ。
        quoted = display_path(name)
        if quoted == name and any(char.isspace() or ord(char) < ASCII_CONTROL_END or
                                  ord(char) == ASCII_DELETE for char in name):
            quoted = json.dumps(name, ensure_ascii=False)
        shown = inventory_display(quoted, INVENTORY_SIGNATURE_CHARS)
        header_shortened[name] = shown != quoted
        language = parsed[name]['language']
        headers[name] = '## ' + shown + ' — ' + language + ' / ' + INVENTORY_METHODS[language]

    prefix = ['# 修正前の既存一覧',
              f"対象{result['targetFiles']}ファイル、解析成功{result['parsedFiles']}ファイル、解析不能{len(result['unparsed'])}件" +
              ('（対象外の不正位置を含む）' if result['targetFiles'] < result['parsedFiles'] + len(result['unparsed']) else '') + '。現在の作業ツリーから生成。']

    for label, entries in (('解析不能', result['unparsed']), ('対象外', result['unsupported'])):
        for entry in entries:
            prefix.append(label + ': ' + inventory_display(entry['file'], INVENTORY_SIGNATURE_CHARS) +
                          ' — ' + inventory_display(entry['reason'], INVENTORY_VALUE_CHARS))

    def note(kept, files, shortened):
        omitted_files = len(parsed) - files
        truncated = kept < total or omitted_files > 0 or shortened
        return ((f'省略: 項目{total - kept}件、ファイル{omitted_files}件' +
                 ('（長い表示も省略）' if shortened else '') + '。') if truncated else '省略なし。', bool(truncated))

    def render():
        kept = sum(len(rows) for sections in selected.values() for rows in sections)
        shortened = any(row[3] for sections in selected.values() for rows in sections for row in rows) or any(
            header_shortened[name] for name in selected)
        annotation, truncated = note(kept, len(selected), shortened)
        lines = [*prefix, annotation]
        for name, sections in sorted(selected.items()):
            lines.append(headers[name])
            for index, (label, rows) in enumerate(zip(labels, sections)):
                lines.append('### ' + label)
                if rows:
                    lines.extend(inventory_code_block([row[2] for row in sorted(rows)]))
                elif entry_counts[name][index] == 0:
                    lines.append('なし')
                omitted = entry_counts[name][index] - len(rows)
                if omitted:
                    lines.append(f'上限により{omitted}件省略。')
        return '\n'.join(lines) + '\n', truncated

    for name in parsed:
        selected[name] = [[], [], []]
    for index, group in enumerate(candidates):
        for row in group:
            selected[row[1]][index].append(row)
    complete, truncated = render()
    if len(complete.encode('utf-8')) <= max_bytes:
        return complete, truncated
    selected.clear()

    def section_size(name, index, count=0, row_bytes=0, fence=len('```')):
        size = row_bytes + 2 * (fence + 1) if count else (len('なし\n'.encode()) if entry_counts[name][index] == 0 else 0)
        omitted = entry_counts[name][index] - count
        if omitted:
            size += len(f'上限により{omitted}件省略。\n'.encode())
        return size

    empty_sizes = {name: len((header + '\n').encode()) + sum(
        len(('### ' + label + '\n').encode()) + section_size(name, index)
        for index, label in enumerate(labels)) for name, header in headers.items()}
    kept, shortened, content_bytes = 0, 0, 0
    section_totals = {}
    prefix_bytes = len(('\n'.join(prefix) + '\n').encode())

    def size(content, count, files, short):
        return prefix_bytes + len((note(count, files, short)[0] + '\n').encode()) + content

    def select(name, index=None, row=None, budget=max_bytes, quota=math.inf):
        nonlocal kept, shortened, content_bytes
        created = name not in selected
        delta = empty_sizes[name] if created else 0
        short = shortened + (header_shortened[name] if created else 0)
        count = kept
        if row is not None:
            rows = [] if created else selected[name][index]
            row_bytes, fence = (0, len('```')) if created else section_totals[name][index]
            next_bytes, next_fence = row_bytes + row[4], max(fence, row[5])
            delta += section_size(name, index, len(rows) + 1, next_bytes, next_fence) - section_size(
                name, index, len(rows), row_bytes, fence)
            short += row[3]
            count += 1
        before = size(content_bytes, kept, len(selected), shortened)
        after = size(content_bytes + delta, count, len(selected) + created, short)
        cost = max(0, after - before)
        if after > budget or cost > quota:
            return None
        if created:
            selected[name] = [[], [], []]
            section_totals[name] = [(0, len('```')) for _ in labels]
        if row is not None:
            selected[name][index].append(row)
            section_totals[name][index] = next_bytes, next_fence
        content_bytes += delta
        kept, shortened = count, short
        return cost

    for group in candidates:
        if group:
            name = group[0][1]
            if name not in selected:
                select(name, budget=max_bytes * INVENTORY_HEADER_SHARE)
    remaining = max(0, max_bytes - size(content_bytes, kept, len(selected), shortened))
    # 近い宣言だけで埋めず、重複リテラルにも容量を残す。
    pending = [[], [], []]
    for index, group in enumerate(candidates):
        used = 0
        for offset, row in enumerate(group):
            cost = select(row[1], index, row, quota=remaining // len(labels) - used)
            if cost is None:
                pending[index].extend(group[offset:])
                break
            else:
                used += cost
    for offset in range(max(map(len, pending), default=0)):
        for index, group in enumerate(pending):
            if offset < len(group):
                row = group[offset]
                if select(row[1], index, row) is None:
                    group.clear()
    for name in parsed:
        if name not in selected:
            select(name)
    text, truncated = render()
    if len(text.encode('utf-8')) > max_bytes:
        text, truncated = '省略\n', True
        if len(text.encode('utf-8')) > max_bytes:
            text = '~'  # 1 byte の上限でも省略を示す。
    return text, truncated


def inventory(args, root, run):
    directory = args.directory.resolve()
    iteration_number(directory)
    require(args.max_bytes > 0, 'limits must be positive')
    ledger = load_ledger(root)
    cwd = Path(run['cwd'])
    positions, errors = finding_locations(ledger)
    files = {}
    for name, line in positions:
        try:
            name = str(safe_relative(cwd, name).relative_to(cwd))
            files.setdefault(name, set()).add(line)
        except EXPECTED_ERRORS as error:
            errors.append({'file': name, 'reason': str(error)})
    errors = [dict(file=name, reason=reason) for name, reason in
              dict.fromkeys((entry['file'], entry['reason']) for entry in errors)]
    result = {'targetFiles': 0, 'parsedFiles': 0, 'methods': {}, 'unparsed': errors,
              'unsupported': [], 'truncated': False}
    parsed = {}
    with tempfile.TemporaryDirectory() as temporary:
        temporary = Path(temporary)
        go_binary, go_error = None, None
        for name, points in sorted(files.items()):
            language = INVENTORY_LANGUAGES.get(Path(name).suffix.lower())
            if language is None:
                result['unsupported'].append({'file': name, 'reason': 'unsupported language'})
                continue
            result['targetFiles'] += 1
            result['methods'][language] = INVENTORY_METHODS[language]
            try:
                path = safe_relative(cwd, name)
                require(not path.is_symlink(), 'symbolic link is not parsed')
                require(path.is_file(), 'not a regular file or file missing')
                data = path.read_bytes()
                if language == 'Python':
                    analysis = python_inventory(data)
                else:
                    request = json.dumps({'file': str(path), 'root': str(cwd), 'source': data.decode('utf-8-sig')}).encode()
                    if language == 'TypeScript':
                        node = shutil.which('node')
                        require(node is not None, 'node not installed')
                        command = [node, str(SKILL / 'scripts/inventory_ts.cjs')]
                    else:
                        if go_binary is None and go_error is None:
                            try:
                                go = shutil.which('go')
                                require(go is not None, 'go not installed')
                                go_binary = temporary / 'inventory-go'
                                # 標準ライブラリだけの単独ファイルを GOPATH モードでビルドし、自動取得・外部解決・利用者の設定を止める。
                                env = dict(os.environ, GOTOOLCHAIN='local', GOWORK='off', GO111MODULE='off',
                                           GOENV='off', GOFLAGS='', GOPROXY='off', GOSUMDB='off')
                                run_command([go, 'build', '-o', str(go_binary), str(SKILL / 'scripts/inventory_go.go')],
                                            temporary, env=env, timeout=INVENTORY_TIMEOUT)
                                require(go_binary.is_file(), 'go build produced no executable')
                            except EXPECTED_ERRORS as error:
                                go_error, go_binary = str(error), None
                        require(go_error is None, go_error)
                        command = [str(go_binary)]
                    response = run_command(command, cwd, data=request, timeout=INVENTORY_TIMEOUT)
                    analysis = parse_json(response.stdout.decode('utf-8'))
                analysis = validate_inventory(analysis)
                # 不正な数値リテラルをこのファイルの解析不能として扱うため、ここで集計を試す。
                inventory_duplicates(analysis['literals'])
                parsed[name] = dict(analysis, language=language, positions=points)
                result['parsedFiles'] += 1
            except INVENTORY_PARSE_ERRORS as error:
                result['unparsed'].append({'file': name, 'reason': str(error)})
    text, result['truncated'] = inventory_markdown(parsed, result, args.max_bytes)
    try:
        save_json(directory / INVENTORY_JSON_FILE, result)
        write_atomic(directory / INVENTORY_FILE, text)
    except EXPECTED_ERRORS:
        invalidate(directory, 'inventory')
        raise
    return result


class ProfileAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        previous = getattr(namespace, '_profile_seen', None)
        if previous is not None and previous != values:
            parser.error('conflicting profiles')
        namespace._profile_seen = values
        setattr(namespace, self.dest, values)


def always_zero(result):
    return 0


def last_checked_tree(root, iteration):
    # snapshot を試みた最後の回だけを見る。その回が複製モード・fixdiff 前・失効なら、古い回の木を終わりの状態としない。
    # snapshot.mode を書く前に止まった回も試みた回なので、snapshot が作る成果物のどれか 1 つでもあれば試みた回とする。
    for number in range(iteration, 0, -1):
        directory = iteration_dir(root, number)
        if not any((directory / name).exists() or (directory / name).is_symlink() for name in SNAPSHOT_ARTIFACTS):
            continue
        try:
            state = valid_diff(directory)
        except EXPECTED_ERRORS:
            return None
        return state['state']['tree'] if state['mode'] == 'tree' else None
    return None


def current_branch(cwd):
    # --short は同名のタグなどがあると短縮の形を変えるため、完全な参照名から接頭辞だけを外す。
    # ブランチ名に含まれる空白を保つため、末尾の改行だけを除く。
    ref = os.fsdecode(run_command(['git', 'symbolic-ref', '-q', 'HEAD'], cwd, allowed=(0, 1)).stdout).removesuffix('\n')
    return ref[len('refs/heads/'):] if ref.startswith('refs/heads/') else None


def require_archive_owner(meta_path, review_id):
    try:
        existing = read_json(meta_path)
    except EXPECTED_ERRORS as error:
        raise Failure(display_path(str(meta_path)) + ': ' + str(error)) from error
    require(isinstance(existing, dict) and existing.get('reviewId') == review_id,
            'archive directory holds another review')


def require_archive_source(path, label, optional=False):
    prefix = display_path(str(path)) + ': ' + label + ' file '
    require(not path.is_symlink(), prefix + 'must not be a link')
    require(path.is_file() or optional and not path.exists(), prefix + 'must be a regular file')


def archive(args, root, run):
    # 写しを次のレビューの範囲やコミットから外す手段が git の無視設定しかないため、git の対象だけを受け付ける。
    require(run['git'], 'archive requires a git target')
    cwd = Path(run['cwd'])
    # .multi-review/ と DIR は resolve するとリンク先へ書けてしまうので字句で扱ってリンクを拒否し、
    # 対象ルートにあたる祖先だけは、リンクを含む論理パスでも受け付けるよう実パスに解決して比べる。
    target = Path(os.path.abspath(args.to))
    base = target.parent
    require(base.name == MULTI_REVIEW_DIR and os.path.realpath(base.parent) == str(cwd) and
            not base.is_symlink() and (base.is_dir() or not base.exists()) and
            not target.is_symlink() and (target.is_dir() or not target.exists()),
            'archive directory must be a directory directly under ' + display_path(str(cwd / MULTI_REVIEW_DIR)))
    # 対象ルートの .multi-review/ で使っている名前（常設の決定事項）は保存先にしない。
    # 大文字小文字を区別しないファイルシステムでも同じパスになるので、区別せずに比べる。
    require(target.name.casefold() != DECISIONS_FILE.casefold(), 'archive directory name is reserved: ' + target.name)
    # carry-meta.json を最初に書き、途中で止まっても同じ reviewId と確かめて再実行で上書きできるようにする。
    # 引き継いだ指摘が 0 件でも、スキップと引き継がなかった未解決の件数を写しに残す。
    sources = (root / LEDGER_FILE, root / DECISIONS_FILE, root / CARRIED_FILE)
    for path, label in zip(sources, ('ledger', 'decisions', 'carried')):
        require_archive_source(path, label, optional=label != 'ledger')
    # 検証した版と別の版を写さないよう、写すバイト列を先に読み、検証の後も変わっていないことを確かめる。
    contents = [source.read_bytes() if source.exists() else None for source in sources]
    ledger_data, decisions_data, carried_data = contents
    paths = [target / name for name in (CARRY_META_FILE, LEDGER_FILE, DECISIONS_FILE, CARRIED_FILE)]
    require(all(not path.is_symlink() and (path.is_file() or not path.exists()) for path in paths),
            'archive file must be a regular file')
    ledger = load_ledger(root)
    decisions = load_decisions_reported(root, ledger, run)
    carried = load_carried(root)
    require(not any(source.is_symlink() for source in sources) and
            [source.read_bytes() if source.exists() else None for source in sources] == contents,
            'review state changed during archive')
    meta_path = target / CARRY_META_FILE
    # 所有元を確かめられない写しは上書きしない。
    if any(path.exists() for path in paths):
        require(meta_path.exists(), 'archive directory holds another review')
        require_archive_owner(meta_path, ledger['reviewId'])
    branch = current_branch(cwd)
    reviewed_branch = run.get('branch', branch)
    require(branch == reviewed_branch, 'archive must run on the reviewed branch '
            f'(reviewed: {reviewed_branch or "detached HEAD"}, current: {branch or "detached HEAD"})')
    if carried and carried['findings']:
        touched = set()
        unknown = False
        try:
            for number in range(1, ledger['iteration'] + 1):
                directory = iteration_dir(root, number)
                if (directory / FIXDIFF_FILE).exists():
                    valid_diff(directory, touched=touched)
                elif (directory / FIX_DIFF_FILE).exists():
                    unknown = True
                    break
        except EXPECTED_ERRORS:
            # 判定できない修正があれば、次の実行で全項目を見直せるようにする。
            unknown = True
        if unknown or touched:
            findings = [dict(item, changed=True) if unknown or carried_finding_touched(cwd, item, touched) else item
                        for item in carried['findings']]
            if findings != carried['findings']:
                carried_data = (json.dumps(dict(carried, findings=findings), indent=2) + '\n').encode('utf-8')
    meta = {'version': CARRY_META_VERSION, 'reviewId': ledger['reviewId'], 'cwd': run['cwd'],
            'branch': reviewed_branch,
            'mode': run['mode'], 'base': run.get('base'), 'paths': run['paths'],
            'tree': last_checked_tree(root, ledger['iteration']), 'iteration': ledger['iteration'],
            'ledger': ledger_counts(ledger), 'carried': carried_data is not None}
    # 決定事項のないレビューも、写しを読む側が同じ形で読めるよう空の決定事項を写す。
    if decisions_data is None:
        decisions_data = (json.dumps(decisions, indent=2) + '\n').encode('utf-8')
    files = {LEDGER_FILE: ledger_data,
             DECISIONS_FILE: decisions_data,
             CARRIED_FILE: carried_data}
    meta['digests'] = {name: digest(data) for name, data in files.items() if data is not None}
    files = {CARRY_META_FILE: json.dumps(meta, indent=2) + '\n', **files}
    created = [directory for directory in (base, target) if not directory.exists()]
    originals = {path: path.read_bytes() if path.exists() else None for path in paths}
    for name, data in files.items():
        path = target / name
        if data is None and originals[path] is None:
            continue
        ignored = run_command(['git', 'check-ignore', '-q', '--', str(path.relative_to(base.parent))], cwd,
                              allowed=(0, 1))
        require(ignored.returncode == 0, 'archive file is not ignored by git: ' + display_path(str(path)))
    replaced = []
    try:
        for name, data in files.items():
            file = target / name
            if file == meta_path:
                # 確認や控えの後に別のレビューが同じ保存先へ要約を置いていることがあるため、控えの有無によらず
                # 毎回まず排他的に作り、既にあれば上書きせずに、その時点の要約で所有を確かめ直してから控える。
                try:
                    write_atomic(file, data, exclusive=True)
                except FileExistsError:
                    require(not file.is_symlink() and file.is_file(), 'archive file must be a regular file')
                    require_archive_owner(file, ledger['reviewId'])
                    originals[file] = file.read_bytes()
                    write_atomic(file, data)
            elif data is not None:
                write_atomic(file, data)
            elif originals[file] is not None:
                file.unlink()
            else:
                continue
            replaced.append(file)
    except BaseException as error:
        restore_state({file: originals[file] for file in replaced}, created, error)
        raise
    return {'files': [str(target / name) for name, data in files.items() if data is not None], 'carryMeta': meta}


COMMANDS = {
    'init': (init, 'root', always_zero),
    'prompts': (prompts, 'iteration', always_zero),
    'review': (review, 'iteration', always_zero),
    'collect': (collect, 'iteration', always_zero),
    'snapshot': (snapshot, 'iteration', always_zero),
    'inventory': (inventory, 'iteration', always_zero),
    'task': (task, 'iteration', always_zero),
    'fixdiff': (fixdiff, 'iteration', always_zero),
    'ledger': (ledger_action, 'root', always_zero),
    'decisions': (decisions_action, 'root', always_zero),
    'carried': (carried_action, 'root', always_zero),
    'archive': (archive, 'root', always_zero),
    'rules': (rules, 'iteration', lambda result: EXIT_CANDIDATES if result.get('exitCode') == EXIT_CANDIDATES else 0),
    'gate': (gate, 'iteration', lambda result: EXIT_AWAITING if result.get('status') == STATUS_AWAITING else 0),
}


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    parsers = {name: sub.add_parser(name) for name in COMMANDS}
    for item in parsers.values():
        item.add_argument('directory', type=Path)
    task_parser = parsers['task']
    task_parser.add_argument('--input', type=Path, required=True)
    init_parser = parsers['init']
    init_parser.add_argument('--cwd', type=Path, required=True)
    init_parser.add_argument('--profile', action=ProfileAction, choices=('default', 'codex'), default='default')
    init_parser.add_argument('--base-summary')
    init_parser.add_argument('--path', action='append', default=[])
    init_parser.add_argument('--roles', default=','.join(DEFAULT_SPECIALISTS))
    init_parser.add_argument('--exclude', choices=REVIEWERS, action='append', default=[])
    init_parser.add_argument('--only', choices=REVIEWERS, action='append', default=[])
    init_parser.add_argument('--ja-review', action='store_true')
    init_parser.add_argument('--no-standing-decisions', action='store_true')
    init_parser.add_argument('--carry-from', type=Path)
    init_parser.add_argument('--ja-skill', type=Path, default=Path('~/.claude/skills/ja-review'))
    init_parser.add_argument('--diff-budget', type=int, default=DIFF_BUDGET)
    init_parser.add_argument('--timeout', type=float, default=REVIEW_TIMEOUT)
    init_parser.add_argument('--ja-timeout', type=float, default=JA_TIMEOUT)
    prompts_parser = parsers['prompts']
    prompts_parser.add_argument('--roles')
    # 空文字の指定も --confirm と併用できないため、未指定は None で区別する。
    prompts_parser.add_argument('--reconsider')
    prompts_parser.add_argument('--confirm', action='store_true')
    prompts_parser.add_argument('--ja-review', action=argparse.BooleanOptionalAction, default=None)
    inventory_parser = parsers['inventory']
    inventory_parser.add_argument('--max-bytes', type=int, default=INVENTORY_MAX_BYTES)
    fixdiff_parser = parsers['fixdiff']
    fixdiff_parser.add_argument('--after-check', action='store_true')
    ledger_parser = parsers['ledger']
    ledger_parser.add_argument('action', choices=('add', 'update', 'fix', 'reject', 'hold', 'render'))
    ledger_parser.add_argument('ids', nargs='*')
    ledger_parser.add_argument('--input', type=Path)
    ledger_parser.add_argument('--iteration', type=int)
    ledger_parser.add_argument('--summary')
    ledger_parser.add_argument('--reason')
    decisions_parser = parsers['decisions']
    decisions_parser.add_argument('action', choices=('add', 'remove', 'render'))
    decisions_parser.add_argument('ids', nargs='*')
    decisions_parser.add_argument('--input', type=Path)
    carried_parser = parsers['carried']
    carried_parser.add_argument('action', choices=('remove',))
    carried_parser.add_argument('ids', nargs='*')
    parsers['archive'].add_argument('--to', type=Path, required=True)
    return p


@contextmanager
def run_lock(root):
    require(root.is_dir(), 'review directory not found')
    with (root / '.mr.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure('another command is updating this review')
        yield


def main():
    p = parser()
    args = p.parse_args()
    if args.command == 'prompts' and args.confirm and (
            args.roles is not None or args.ja_review is not None or args.reconsider is not None):
        p.error('--confirm cannot be combined with --roles, --ja-review, --no-ja-review or --reconsider')
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    try:
        root = args.directory.resolve()
        handler, root_kind, exit_code = COMMANDS[args.command]
        if root_kind == 'iteration':
            iteration_number(root)
            root = root.parent
        if args.command == 'init':
            args.target = target_root(args, root)
            root.mkdir(parents=True, exist_ok=True)
        with run_lock(root):
            # run.json が壊れていても旧出力を使わせないため、指定されたコマンドの出力を読み込み前に失効させる。
            if args.command in INVALIDATE_BEFORE_LOAD:
                invalidate(args.directory.resolve(), args.command)
            if args.command == 'archive':
                require_archive_source(root / RUN_FILE, 'run')
            run = None if args.command == 'init' else load_run(root)
            result = handler(args, root, run)
        print(json.dumps(result))
        return exit_code(result)
    except KeyboardInterrupt as error:
        print('interrupted', file=sys.stderr)
        for note in getattr(error, '__notes__', []):
            print(note, file=sys.stderr)
        return 1
    except EXPECTED_ERRORS as error:
        print(str(error), file=sys.stderr)
        for note in getattr(error, '__notes__', []):
            print(note, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
