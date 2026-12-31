import hashlib
import json
import importlib.util
import io
from contextlib import redirect_stderr
from unittest.mock import patch
import os
import re
import fcntl
import shutil
import signal
import stat
import time
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import indent
import unittest

CLI = Path(__file__).resolve().parents[1] / 'scripts/mr.py'
spec = importlib.util.spec_from_file_location('mr', CLI)
mr = importlib.util.module_from_spec(spec)
with patch.object(sys, 'dont_write_bytecode', True):
    spec.loader.exec_module(mr)


class CLIExamples(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.run = self.root / 'multi-review-test'
        self.run.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        # 非 git のテスト環境で、一時ディレクトリより上のリポジトリを見つけないようにする。
        self.env = dict(os.environ, PATH=str(self.bin), GIT_CONFIG_NOSYSTEM='1',
                        GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE='1',
                        GIT_CEILING_DIRECTORIES=str(self.root),
                        HOME=str(self.root / 'home'), XDG_CONFIG_HOME=str(self.root / 'config'),
                        XDG_DATA_HOME=str(self.root / 'data'), MR_NO_STATS='0')
        for name in ('git', 'diff', 'bash', 'tr'):
            (self.bin / name).symlink_to(shutil.which(name))
        self.fake('claude', "print('問題なし')\n")
        self.fake('codex', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')\n")
        self.call('init', self.run, '--cwd', self.repo, '--path', '.')
        self.iter = self.run / 'iter-1'

    def write_json(self, path, value):
        path.write_text(json.dumps(value), encoding='utf-8')

    def read_json(self, path):
        return json.loads(path.read_text(encoding='utf-8'))

    def call(self, *args, code=0, timeout=None):
        result = subprocess.run([sys.executable, str(CLI), *map(str, args)],
                                env=self.env, cwd=self.root, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        if code == 1:
            self.assertTrue(result.stderr.strip(), 'failure needs a diagnostic')
            self.assertNotIn('Traceback', result.stderr)
        self.last_stderr = result.stderr
        return json.loads(result.stdout) if result.stdout else None

    def fail_replacement(self, target, *args):
        launcher = """import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import mr
target = Path(sys.argv.pop(1))
# 既存のファイルを置き換える os.replace と、排他的に作る os.link のどちらで置いても失敗させる。
def failing(original):
    def place(source, destination):
        if Path(destination) == target:
            raise OSError('injected replacement failure')
        return original(source, destination)
    return place
with patch.object(mr.os, 'replace', failing(mr.os.replace)), patch.object(mr.os, 'link', failing(mr.os.link)):
    sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(target), *map(str, args)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('injected replacement failure', result.stderr)

    def fail_replacement_and_rollback(self, target, restore, *args):
        launcher = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import mr
target, restore = Path(sys.argv.pop(1)), Path(sys.argv.pop(1))
original_replace = mr.os.replace
seen = []
def replace(source, destination):
    destination = Path(destination)
    if destination == target:
        raise OSError('injected replacement failure')
    if destination == restore and destination in seen:
        raise OSError('injected restore failure')
    seen.append(destination)
    return original_replace(source, destination)
def remove(original):
    def failing(path, *args, **kwargs):
        if path == restore:
            raise OSError('injected restore failure')
        return original(path, *args, **kwargs)
    return failing
mr.os.replace = replace
Path.unlink = remove(Path.unlink)
Path.rmdir = remove(Path.rmdir)
sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent),
                                 str(target), str(restore), *map(str, args)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ['injected replacement failure', f'{restore}: injected restore failure'])

    def fail_tree_generation(self):
        self.fake('git', 'import os,sys\n'
                  "if 'write-tree' in sys.argv: sys.exit('injected tree failure')\n"
                  + 'os.execv(' + repr(shutil.which('git')) + ', ["git", *sys.argv[1:]])\n')

    def review_after_start(self):
        # Start the timeout only after the fake CLI and its child have reported readiness.
        launcher = """import sys,time,subprocess
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import mr
review_cwd = Path(sys.argv.pop(1))
original = subprocess.Popen.communicate
def communicate(process, *args, **kwargs):
    if kwargs.get('timeout') is not None:
        marker = review_cwd / ('started-' + str(process.pid))
        end = time.monotonic() + 15
        while not marker.is_file() and time.monotonic() < end:
            time.sleep(.01)
        assert marker.is_file(), 'fake CLI did not start'
    return original(process, *args, **kwargs)
with patch.object(subprocess.Popen, 'communicate', communicate):
    sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(self.repo), 'review', str(self.iter)],
                                env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('all reviewers failed', result.stderr)
        return self.read_json(self.iter / 'review.json')

    def replace_review_output(self, directory, text, source='claude-general'):
        # 出力を書き換え、ハッシュを揃えて報告形式だけを検証する。
        review = self.read_json(directory / 'review.json')
        job = next(j for j in review['reviewers'] if j['source'] == source)
        Path(job['output']).write_text(text)
        job['outputHash'] = mr.digest(text.encode())
        self.write_json(directory / 'review.json', review)

    def fake(self, name, body):
        path = self.bin / name
        self.assertEqual(path.parent, self.bin)
        path.unlink(missing_ok=True)
        path.write_text('#!' + sys.executable + '\n' + body, encoding='utf-8')
        path.chmod(0o755)

    def assert_process_stopped(self, pid):
        process = subprocess.run(['ps', '-o', 'stat=', '-p', pid], capture_output=True, text=True)
        self.assertEqual(process.stderr, '')
        self.assertTrue(not process.stdout.strip() or process.stdout.strip().startswith('Z'),
                        'child is still running: ' + pid)

    def fake_render_guard(self):
        self.fake('jev-guard', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('--out')+1]).write_text('ledger')\n")

    def finding(self, **overrides):
        return dict({'severity': '中', 'source': 'codex-general', 'file': '日本語.py',
                     'line': 3, 'problem': '不備'}, **overrides)

    def add(self, **overrides):
        source = self.root / 'input.json'
        self.write_json(source, self.finding(**overrides))
        return self.call('ledger', self.run, 'add', '--input', source)

    def decision(self, **overrides):
        return dict({'type': 'policy', 'body': '表示文言は各解析器が出す',
                     'reason': '表示契約を維持する'}, **overrides)

    def add_decisions(self, value):
        source = self.root / 'decisions-input.json'
        self.write_json(source, value)
        return self.call('decisions', self.run, 'add', '--input', source)

    def fake_agy(self, general="print('問題なし')", ja="print('指摘なし')"):
        self.fake('agy', f"""import json
import sys
from pathlib import Path
assert Path.cwd() == Path({str(self.repo)!r})
if '--settings' in sys.argv:
    assert sys.argv[1:-1] == ['--model', 'gemini-4-neon-medium', '--mode', 'plan', '--input-format', 'text', '--settings']
    settings = json.loads(sys.argv[-1])
    path, = settings['permissions']['allow']
    assert path.startswith('read_file(') and path.endswith(')')
    directory = Path(path[len('read_file('):-1])
    assert directory.is_absolute() and Path({str(self.root)!r}) in directory.parents
    assert settings == {{'permissions': {{'deny': ['command(*)', 'write_file(*)', 'mcp(*)'],
                                         'allow': [f'read_file({{directory}})']}}}}
    prompt = sys.stdin.buffer.read()
    assert prompt == (directory / 'agy-general.prompt.md').read_bytes()
    assert prompt.splitlines()[0].decode() == 'このレビューではシェルコマンドを実行できない。ファイルの読み取りと検索のツールだけを使う。'
{indent(general, '    ')}
    sys.exit(0)
assert sys.argv[1:6] == ['--model', 'gemini-4-neon-medium', '--mode', 'plan', '-p']
assert len(sys.argv) == 7 and sys.argv[-1]
assert sys.stdin.buffer.read() == b''
{ja}
""")

    def test_agy_selection(self):
        skill = self.ja_skill()
        (self.repo / 'ja.txt').write_text('日本語\n')
        claude, codex, agy = 'claude-general', 'codex-general', 'agy-general'
        for index, (roles, options, expected) in enumerate([
                ('bug-hunt', ('--profile', 'default'), [claude, codex, agy, 'claude-bug-hunt']),
                ('test-quality', ('--profile', 'codex'), [claude, codex, agy, 'codex-test-quality']),
                ('bug-hunt', ('--only', 'agy'), [agy]),
                ('bug-hunt', ('--exclude', 'agy', '--ja-review'), [claude, codex, 'claude-bug-hunt', 'ja-review']),
                ('bug-hunt', ('--exclude', 'ja-review', '--ja-review'), [claude, codex, agy, 'claude-bug-hunt']),
                ('bug-hunt', ('--exclude', 'claude', '--exclude', 'codex'), [agy])]):
            with self.subTest(options=options):
                root = self.root / f'review-{index}'
                self.call('init', root, '--cwd', self.repo, '--path', 'ja.txt',
                          '--ja-skill', skill, '--roles', roles, *options)
                jobs = self.call('prompts', root / 'iter-1')['reviewers']
                self.assertEqual([job['source'] for job in jobs], expected)
        self.call('init', self.root / 'excluded', '--cwd', self.repo, '--path', 'ja.txt',
                  '--only', 'agy', '--exclude', 'agy', code=1)
        self.assertIn('all reviewers excluded', self.last_stderr)

    def test_agy_availability_and_legacy_run(self):
        (self.repo / 'a.txt').write_text('変更\n')
        self.fake_agy()
        (self.bin / 'codex').unlink()
        self.initialize('--path', 'a.txt', '--profile', 'codex', '--roles', 'bug-hunt')
        jobs = self.call('prompts', self.iter)['reviewers']
        self.assertEqual([job['source'] for job in jobs], ['claude-general', 'codex-general', 'agy-general'])
        self.assertEqual(self.call('review', self.iter)['absent'], ['codex-general'])
        (self.bin / 'agy').unlink()
        result = self.call('review', self.iter)
        self.assertEqual(result['absent'], ['agy-general', 'codex-general'])
        job = next(job for job in result['reviewers'] if job['source'] == 'agy-general')
        self.assertEqual((job['reason'], job['attempts']), ('not installed', []))
        self.assertEqual(result['failedBatches'], [])

        self.fake('codex', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')")
        self.initialize('--path', 'a.txt', '--roles', '')
        jobs = self.call('prompts', self.iter)['reviewers']
        self.assertEqual([job['source'] for job in jobs], ['claude-general', 'codex-general'])
        self.assertEqual(self.call('review', self.iter)['absent'], [])
        skill = self.ja_skill()
        run = self.initialize('--path', 'a.txt', '--roles', '', '--ja-review', '--ja-skill', skill,
                              '--exclude', 'claude', '--exclude', 'codex')
        second = self.run / 'iter-2'
        self.assertEqual([job['source'] for job in self.call('prompts', second)['reviewers']], ['agy-general'])
        del run['reviewerSelectionVersion']
        self.write_json(self.run / 'run.json', run)
        self.assertEqual([job['source'] for job in self.call('prompts', second)['reviewers']], ['ja-review'])
        self.assertEqual(self.call('review', second)['absent'], [])

    def test_init_agy_selection_requires_cli(self):
        (self.repo / 'a.txt').write_text('English only\n')
        for installed in (False, True):
            if installed:
                self.fake_agy()
            for index, options in enumerate([
                    ('--only', 'agy'),
                    ('--only', 'ja-review', '--ja-review'),
                    ('--only', 'agy', '--only', 'ja-review', '--ja-review'),
                    ('--exclude', 'claude', '--exclude', 'codex', '--ja-review'),
                    ('--exclude', 'claude', '--exclude', 'codex')]):
                with self.subTest(installed=installed, options=options):
                    root = self.root / f'agy-{installed}-{index}'
                    self.call('init', root, '--cwd', self.repo, '--path', 'a.txt',
                              '--ja-skill', self.root / 'missing-skill', *options, code=0 if installed else 1)
                    self.assertEqual((root / 'run.json').is_file(), installed)
                    if not installed:
                        self.assertEqual(self.last_stderr.strip(), 'agy not installed')

            root = self.root / f'agy-all-excluded-{installed}'
            self.call('init', root, '--cwd', self.repo, '--path', 'a.txt', '--ja-review',
                      '--exclude', 'claude', '--exclude', 'codex', '--exclude', 'agy', '--exclude', 'ja-review', code=1)
            self.assertEqual(self.last_stderr.strip(), 'all reviewers excluded')
            self.assertFalse((root / 'run.json').exists())

    def test_invalid_reviewer_selection_version(self):
        path = self.run / 'run.json'
        run = self.read_json(path)
        for version in (2, -1, '1', 1.0, True, None):
            with self.subTest(version=version):
                self.write_json(path, dict(run, reviewerSelectionVersion=version))
                self.call('prompts', self.iter, code=1)
                self.assertEqual(self.last_stderr.strip(), 'invalid run state')
        self.fake_agy()
        self.write_json(path, dict(run, reviewerSelectionVersion=0))
        jobs = self.call('prompts', self.iter, '--roles', '')['reviewers']
        self.assertEqual([job['source'] for job in jobs], ['claude-general', 'codex-general'])

    def test_ja_review_rejects_inconsistent_cli(self):
        (self.repo / 'ja.txt').write_text('日本語\n')
        self.ja_initialize('--path', 'ja.txt')
        self.call('prompts', self.iter)
        self.call('review', self.iter)
        for filename, command in [('prompts.json', 'review'), ('review.json', 'collect')]:
            with self.subTest(filename=filename):
                path = self.iter / filename
                state = self.read_json(path)
                job = next(job for job in state['reviewers'] if job['source'] == 'ja-review')
                job.update(cli='claude', effort='medium')
                self.write_json(path, state)
                self.call(command, self.iter, code=1)
                self.assertEqual(self.last_stderr.strip(), f'invalid {filename} reviewer')

    def test_agy_stdin_report_and_stats(self):
        (self.repo / 'a.txt').write_text('変更\n')
        self.fake_agy()
        self.initialize('--path', 'a.txt', '--only', 'agy')
        job, = self.call('prompts', self.iter)['reviewers']
        prompt, output = self.iter / 'agy-general.prompt.md', self.iter / 'agy-general.md'
        self.assertEqual((job['prompt'], job['output']), (str(prompt), str(output)))
        # Linux で単一引数の上限になる 128 KiB の前後でも標準入力は全文を運べる。
        first_line = prompt.read_bytes().splitlines(keepends=True)[0]
        for size in (131071, 131072, 131073):
            with self.subTest(size=size):
                prefix = first_line + ('日本語' * 14000).encode()
                prompt.write_bytes(prefix + b'x' * (size - len(prefix) - 1) + b'\n')
                self.fake_agy(f"assert prompt == Path({str(prompt)!r}).read_bytes()\nprint('問題なし')")
                job, = self.call('review', self.iter)['reviewers']
                self.assertEqual(job['status'], 'success')
                self.assertEqual(output.read_text(), '問題なし\n')
                self.assertEqual(self.call('collect', self.iter)['findings'], [])
        self.fake_agy("print(" + repr(self.report(1, path='a.txt')) + ")")
        self.call('review', self.iter)
        finding, = self.call('collect', self.iter)['findings']
        self.assertEqual(finding['source'], 'agy-general')
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['collected']['bySource'], {'agy-general': 1})

    def test_agy_retry_and_failed_batches(self):
        (self.repo / 'ja.txt').write_text('日本語\n')
        skill = self.ja_skill()
        self.initialize('--path', 'ja.txt', '--roles', '', '--ja-review', '--ja-skill', skill)
        self.call('prompts', self.iter)
        marker = self.root / 'attempted'
        self.fake_agy(f"marker = Path({str(marker)!r})\nif marker.exists():\n    print('問題なし')\nmarker.touch()")
        result = self.call('review', self.iter)
        job = next(job for job in result['reviewers'] if job['source'] == 'agy-general')
        self.assertEqual([attempt['reason'] for attempt in job['attempts']], ['no valid report', None])
        self.assertEqual(job['status'], 'success')
        self.assertEqual(result['absent'], [])
        for body, reason in [("raise SystemExit(7)", 'exit 7'), ("print('  ')", 'no valid report'),
                             ("print('挨拶だけ')", 'no valid report'), ("print('指摘なし')", 'no valid report'),
                             ('import time\ntime.sleep(30)', 'timeout')]:
            with self.subTest(body=body):
                if reason == 'timeout':
                    plan_path = self.iter / 'prompts.json'
                    plan = self.read_json(plan_path)
                    next(job for job in plan['reviewers'] if job['source'] == 'agy-general')['timeout'] = .2
                    self.write_json(plan_path, plan)
                self.fake_agy(body, 'raise SystemExit(9)')
                result = self.call('review', self.iter)
                self.assertEqual(result['absent'], ['agy-general', 'ja-review'])
                job = next(job for job in result['reviewers'] if job['source'] == 'agy-general')
                self.assertEqual([attempt['reason'] for attempt in job['attempts']], [reason, reason])
                batch, = result['failedBatches']
                self.assertEqual(Path(batch['output']).parent.name, 'ja-review')
                self.assertEqual(self.call('collect', self.iter)['failedBatches'], [batch])

    def test_agy_large_diff_uses_same_target_as_other_general_reviewers(self):
        self.changed_repository('--roles', '')
        file = self.repo / 'a.txt'
        baseline = self.git('diff', 'HEAD')
        file.write_text('change' + 'x' * (200001 - len(baseline)) + '\n')
        diff = self.git('diff', 'HEAD')
        self.assertEqual(len(diff), 200001)
        self.fake_agy()
        jobs = self.call('prompts', self.iter)['reviewers']
        self.assertEqual([job['source'] for job in jobs], ['claude-general', 'codex-general', 'agy-general'])
        target = self.iter / 'target.diff'
        self.assertEqual(target.read_bytes(), diff)
        for job in jobs:
            prompt = Path(job['prompt']).read_text()
            self.assertIn(str(target), prompt)
            self.assertEqual(prompt.startswith('このレビューではシェルコマンドを実行できない。'),
                             job['source'] == 'agy-general')
        self.fake_agy(f"assert directory == Path({str(target.parent)!r})\n"
                      f"assert (directory / 'target.diff').read_bytes().endswith(b'change' + b'x' * {200001 - len(baseline)} + b'\\n')\n"
                      "print('問題なし')")
        self.assertEqual(self.call('review', self.iter)['absent'], [])

    def test_confirm_examples_reviewers_and_records(self):
        skill = self.ja_skill()
        (self.repo / 'ja.txt').write_text('校閲対象')
        for index, (options, missing, expected) in enumerate([
                ([], None, [('claude-general', 'claude-opus-5-5', 'medium'),
                            ('codex-general', 'gpt-6.3-astra', 'medium'),
                            ('agy-general', 'gemini-4-neon-medium', None),
                            ('claude-bug-hunt', 'claude-opus-5-5', 'high'),
                            ('claude-test-quality', 'claude-opus-5-5', 'high')]),
                (['--profile', 'codex'], None,
                 [('claude-general', 'claude-opus-5-5', 'high'),
                  ('codex-general', 'gpt-6.3-astra', 'medium'),
                  ('agy-general', 'gemini-4-neon-medium', None),
                  ('codex-bug-hunt', 'gpt-6.3-astra', 'high'),
                  ('codex-test-quality', 'gpt-6.3-astra', 'high')]),
                (['--only', 'codex'], None, [('codex-general', 'gpt-6.3-astra', 'medium')]),
                (['--profile', 'codex', '--only', 'codex'], None,
                 [('codex-general', 'gpt-6.3-astra', 'medium'),
                  ('codex-bug-hunt', 'gpt-6.3-astra', 'high'),
                  ('codex-test-quality', 'gpt-6.3-astra', 'high')]),
                ([], 'claude', [('claude-general', 'claude-opus-5-5', 'medium'),
                                ('codex-general', 'gpt-6.3-astra', 'medium'),
                                ('agy-general', 'gemini-4-neon-medium', None)]),
                ([], 'agy', [('claude-general', 'claude-opus-5-5', 'medium'),
                             ('codex-general', 'gpt-6.3-astra', 'medium'),
                             ('claude-bug-hunt', 'claude-opus-5-5', 'high'),
                             ('claude-test-quality', 'claude-opus-5-5', 'high')]),
                (['--exclude', 'claude', '--exclude', 'codex', '--exclude', 'agy', '--ja-review'], None, [])]):
            with self.subTest(options=options, missing=missing):
                root = self.root / f'confirm-{index}'
                self.call('init', root, '--cwd', self.repo, '--path', '.', '--roles', '',
                          '--diff-budget', '1', '--ja-skill', skill, *options)
                if missing:
                    (self.bin / missing).unlink()
                try:
                    before = self.read_json(root / 'run.json')
                    if not expected:
                        normal = self.call('prompts', root / 'iter-1')
                        self.assertTrue(normal['reviewers'])
                        self.assertTrue(all(j['source'] == 'ja-review' for j in normal['reviewers']))
                    plan = self.call('prompts', root / 'iter-1', '--confirm', code=0 if expected else 1)
                    if not expected:
                        self.assertIn('no reviewer selected', self.last_stderr)
                    saved = self.read_json(root / 'run.json')
                    self.assertEqual(saved['roles'], before['roles'])
                    self.assertEqual(saved['jaReview'], before['jaReview'])
                    self.assertEqual(saved['confirmIterations'], [1] if expected else [])
                    if expected:
                        self.assertEqual([(j['source'], j['model'], j['effort'])
                                          for j in plan['reviewers']], expected)
                        self.assertIs(plan['confirm'], True)
                        self.assertEqual(plan['iteration'], 1)
                        self.assertEqual(plan, self.read_json(root / 'iter-1/prompts.json'))
                        result = self.call('review', root / 'iter-1')
                        self.assertEqual(result['absent'], [missing + '-general'] if missing == 'claude' else [])
                        self.assertEqual(self.call('collect', root / 'iter-1')['findings'], [])
                        self.stats_gate(root / 'iter-1')
                        self.assertIs(self.stats_rows()[-1]['confirm'], True)
                finally:
                    if missing == 'agy':
                        self.fake_agy()
                    elif missing:
                        self.fake(missing, "print('問題なし')\n")

    def test_confirm_examples_repeats_limits_and_argument_errors(self):
        self.call('prompts', self.iter)
        for options in [('--roles', ''), ('--reconsider', ''), ('--ja-review',), ('--no-ja-review',)]:
            for ordered in [('--confirm', *options), (*options, '--confirm')]:
                with self.subTest(options=ordered):
                    saved = {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}
                    self.call('prompts', self.iter, *ordered, code=2)
                    self.assertIn('--confirm cannot be combined', self.last_stderr)
                    self.assertEqual({p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}, saved)
        for number, confirm, history in [(1, True, [1]), (1, False, [1]), (1, True, [1]),
                                         (2, True, [1, 2]), (2, True, [1, 2])]:
            directory = self.run / f'iter-{number}'
            plan = self.call('prompts', directory, *(['--confirm'] if confirm else []))
            self.assertIs(plan['confirm'], confirm)
            self.assertEqual(self.read_json(self.run / 'run.json')['confirmIterations'], history)
            self.stats_gate(directory)
            self.assertIs(self.stats_rows()[-1]['confirm'], confirm)
        second = self.run / 'iter-2'
        self.call('review', second)
        self.call('collect', second)
        self.call('prompts', second, '--confirm')
        for name in ('review.json', 'collected.json', 'collected.md'):
            self.assertFalse((second / name).exists())
        self.call('prompts', self.run / 'iter-3')
        saved = {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}
        self.call('prompts', self.run / 'iter-3', '--confirm', code=1)
        self.assertIn('limit 2', self.last_stderr)
        self.assertEqual({p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}, saved)
        for directory, reason in [(self.iter, 'invalid iteration transition'),
                                  (self.run / 'iter-5', 'invalid iteration transition'),
                                  (self.run / 'iter-6', 'iteration must be iter-1 through iter-5')]:
            self.call('prompts', directory, '--confirm', code=1)
            self.assertIn(reason, self.last_stderr)
            self.assertEqual({p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}, saved)

    def test_confirm_iterations_reject_invalid_run_state(self):
        path = self.run / 'run.json'
        run = self.read_json(path)
        for value in (None, {}, [1, 2, 3], [1, 1], [2, 1], [0], [6], [True], ['1']):
            with self.subTest(value=value):
                self.write_json(path, dict(run, confirmIterations=value))
                self.call('decisions', self.run, 'render', code=1)
                self.assertIn('invalid run state', self.last_stderr)

    def test_confirm_examples_decisions_and_current_status(self):
        self.add(problem='却下本文')
        self.add(problem='保留本文')
        self.add(problem='修正対象')
        self.add(problem='未解決本文')
        self.call('ledger', self.run, 'fix', 'F3', '--iteration', '1', '--summary', '確認する修正概要')
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下理由')
        self.call('ledger', self.run, 'hold', 'F2', '--reason', '保留理由')
        self.add_decisions([self.decision(body='異議対象', findingIds=['F1', 'F2']),
                            self.decision(body='異議対象2', findingIds=['F1']),
                            self.decision(body='関連なし'),
                            self.decision(type='triage', body='再報告基準', findingIds=['F1']),
                            self.decision(body='保留だけ', findingIds=['F2']),
                            *[self.decision(body=f'関連なし{n}') for n in range(6, 10)],
                            self.decision(body='異議対象10', findingIds=['F1']),
                            self.decision(body='未解決だけの方針', findingIds=['F4'])])
        value = self.read_json(self.run / 'decisions.json')
        value['decisions'].reverse()
        self.write_json(self.run / 'decisions.json', value)
        for directory in (self.iter, self.run / 'iter-2'):
            for job in self.call('prompts', directory, '--confirm')['reviewers']:
                text = Path(job['prompt']).read_text()
                if directory.name == 'iter-2':
                    self.assertIn('前回の修正概要:\nF3 確認する修正概要', text)
                else:
                    self.assertNotIn('前回の修正概要', text)
                self.assertIn('## 異議を出してよい方針', text)
                self.assertIn('D1（記録: iter-1、関連: F1, F2）異議対象\n', text)
                self.assertIn('異議対象2', text)
                self.assertIn('異議対象10', text)
                self.assertLess(text.index('D1（'), text.index('D2（'))
                self.assertLess(text.index('D2（'), text.index('D10（'))
                self.assertIn('理由: 表示契約を維持する', text)
                self.assertIn('誤っている可能性がある。具体的な不備を示せるなら決定 ID', text)
                self.assertIn('保留本文 理由: 保留理由', text)
                self.assertIn(mr.CONFIRM_REJECTED_HEADING + '\nF1 日本語.py:3 却下本文 理由: 却下理由', text)
                decisions = text[text.index('## 異議を出してよい方針'):text.index('レビュー対象（')]
                for excluded in ('却下本文', '却下理由'):
                    self.assertNotIn(excluded, decisions)
                for excluded in ('関連なし', '再報告基準', '保留だけ',
                                 '未解決だけの方針', '指摘は出さない'):
                    self.assertNotIn(excluded, text)
        for action, options in [('fix', ['--iteration', '2', '--summary', '修正']),
                                ('hold', ['--reason', '見送り'])]:
            self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下理由')
            self.call('ledger', self.run, action, 'F1', *options)
            plan = self.call('prompts', self.run / 'iter-2', '--confirm')
            for job in plan['reviewers']:
                text = Path(job['prompt']).read_text()
                self.assertNotIn('異議を出してよい方針', text)
                self.assertNotIn(mr.CONFIRM_REJECTED_HEADING, text)
                if action == 'hold':
                    self.assertIn('F1 日本語.py:3 却下本文 理由: 見送り', text.splitlines())
        self.stats_gate(self.run / 'iter-2')
        self.assertEqual(self.stats_rows()[-1]['decisions']['triage'], 1)

    def test_confirm_finding_sections_and_normal_rereview(self):
        self.add(file='first.py', line=1, problem='最初の却下')
        self.add(file='hold.py', line=2, problem='保留本文')
        self.add(file='next.py', line=4, problem='次の却下\n問題の続き')
        self.add(file='fixed.py', line=5, problem='修正済みの本文')
        self.add(file='unresolved.py', line=6, problem='未解決の本文')
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '最初の却下理由')
        self.call('ledger', self.run, 'hold', 'F2', '--reason', '保留理由')
        self.call('ledger', self.run, 'reject', 'F3', '--reason', '次の却下理由\n理由の続き')
        self.call('ledger', self.run, 'fix', 'F4', '--iteration', '1', '--summary', '修正概要')

        considered = '検討済みのため再報告不要（前提変更で再評価する項目を除く）:\n'
        rejected = mr.CONFIRM_REJECTED_HEADING + '\n'
        first = 'F1 first.py:1 最初の却下 理由: 最初の却下理由\n'
        held = 'F2 hold.py:2 保留本文 理由: 保留理由\n'
        third = 'F3 next.py:4 次の却下\n問題の続き 理由: 次の却下理由\n理由の続き'
        fixes = '前回の修正概要:\nF4 修正概要'
        confirm_sections = considered + held + rejected + first + third
        second = self.run / 'iter-2'
        for directory, options, expected in [
                (self.iter, ['--confirm'], confirm_sections),
                (second, [], considered + first + held + third + '\n' + fixes),
                (second, ['--confirm'], confirm_sections + '\n' + fixes)]:
            with self.subTest(iteration=directory.name, options=options):
                for job in self.call('prompts', directory, *options)['reviewers']:
                    content = Path(job['prompt']).read_bytes()
                    self.assertEqual(content[content.index(considered.encode()):], expected.encode())

    def test_confirm_finding_sections_with_empty_status_groups(self):
        considered = '検討済みのため再報告不要（前提変更で再評価する項目を除く）:\n'
        for expected in ('', 'F1 日本語.py:3 不備 理由: 保留理由'):
            with self.subTest(held=bool(expected)):
                if expected:
                    self.add()
                    self.call('ledger', self.run, 'hold', 'F1', '--reason', '保留理由')
                for job in self.call('prompts', self.iter, '--confirm')['reviewers']:
                    text = Path(job['prompt']).read_text()
                    self.assertEqual(text[text.index(considered):], considered + expected)
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下理由')
        for job in self.call('prompts', self.iter, '--confirm')['reviewers']:
            text = Path(job['prompt']).read_text()
            self.assertIn(considered + '\n' + mr.CONFIRM_REJECTED_HEADING, text)
            self.assertEqual(text.split('\n')[-1], 'F1 日本語.py:3 不備 理由: 却下理由')

    def test_confirm_examples_unlinked_standing_policy_and_target_diff(self):
        self.changed_repository('--diff-budget', '1')
        config = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        config.parent.mkdir(parents=True)
        self.write_json(config, self.decision())
        root = self.root / 'standing-confirm'
        self.call('init', root, '--cwd', self.repo)
        plan = self.call('prompts', root / 'iter-1')
        for job in plan['reviewers']:
            text = Path(job['prompt']).read_text()
            self.assertIn('## 決定事項', text)
            self.assertIn(self.decision()['body'], text)
        plan = self.call('prompts', root / 'iter-1', '--confirm')
        for job in plan['reviewers']:
            text = Path(job['prompt']).read_text()
            self.assertNotIn('異議を出してよい方針', text)
            self.assertNotIn(self.decision()['body'], text)
        plan = self.call('prompts', self.iter, '--confirm')
        self.assertIn('+change', (self.iter / 'target.diff').read_text())
        self.assertTrue(all(str(self.iter / 'target.diff') in Path(j['prompt']).read_text()
                            for j in plan['reviewers']))

    def test_confirm_examples_legacy_stats_and_fifth_iteration(self):
        run = self.read_json(self.run / 'run.json')
        run.pop('confirmIterations', None)
        self.write_json(self.run / 'run.json', run)
        self.stats_gate()
        self.assertIs(self.stats_rows()[-1]['confirm'], False)
        plan = self.call('prompts', self.iter)
        plan.pop('confirm')
        self.write_json(self.iter / 'prompts.json', plan)
        self.call('review', self.iter)
        self.stats_gate()
        self.assertIs(self.stats_rows()[-1]['confirm'], False)
        for number in range(2, 6):
            self.call('prompts', self.run / f'iter-{number}', *(['--confirm'] if number == 5 else []))
        self.assertEqual(self.read_json(self.run / 'run.json')['confirmIterations'], [5])
        saved = {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}
        self.call('prompts', self.run / 'iter-6', '--confirm', code=1)
        self.assertIn('iteration must be iter-1 through iter-5', self.last_stderr)
        self.assertEqual({p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}, saved)

    def test_confirm_save_failures_do_not_consume_iteration_or_count(self):
        self.add()
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下理由')
        self.call('prompts', self.iter)
        original = [(self.run / name).read_bytes() for name in ('run.json', 'findings.json')]
        second = self.run / 'iter-2'
        second.mkdir()
        for path in [second / 'claude.prompt.md', second / 'target.json', self.run / 'findings.json',
                     self.run / 'run.json', self.run / 'ledger.md', second / 'prompts.json']:
            with self.subTest(path=path):
                self.fail_replacement(path, 'prompts', second, '--confirm')
                self.assertEqual([(self.run / name).read_bytes() for name in ('run.json', 'findings.json')], original)
                self.assertFalse((second / 'prompts.json').exists())
        plan = self.call('prompts', second, '--confirm')
        for job in plan['reviewers']:
            self.assertIn(mr.CONFIRM_REJECTED_HEADING, Path(job['prompt']).read_text())
        self.assertEqual(self.read_json(self.run / 'run.json')['confirmIterations'], [2])

    def test_confirm_rollback_failure_preserves_error_and_restores_run(self):
        renamed = self.run.with_name('multi-review-\udcff')
        self.run.rename(renamed)
        self.run = renamed
        self.iter = self.run / 'iter-1'
        self.call('prompts', self.iter)
        originals = {self.run / name: (self.run / name).read_bytes()
                     for name in ('findings.json', 'run.json')}
        second = self.run / 'iter-2'
        write = mr.write_atomic
        def failing_write(path, data):
            nonlocal primary_failed, rollback_failed
            if path == failure_path and not primary_failed:
                primary_failed = True
                raise failure_type('injected save failure')
            if primary_failed and path == failed_path and not rollback_failed:
                rollback_failed = True
                raise OSError('injected rollback failure')
            return write(path, data)
        for failure_path in (second / 'prompts.json', self.run / 'run.json'):
            for failure_type in (OSError, KeyboardInterrupt):
                for failed_path in originals:
                    with self.subTest(save=failure_path, error=failure_type, rollback=failed_path):
                        primary_failed = rollback_failed = False
                        for path, original in originals.items():
                            write(path, original)
                        with patch.object(sys, 'argv', ['mr', 'prompts', str(second), '--confirm']), \
                                patch.dict(os.environ, self.env), patch.object(mr.signal, 'signal'), \
                                patch.object(mr, 'write_atomic', failing_write), redirect_stderr(io.StringIO()) as stderr:
                            self.assertEqual(mr.main(), 1)
                        self.assertIn('interrupted' if failure_type is KeyboardInterrupt else 'injected save failure',
                                      stderr.getvalue().splitlines())
                        self.assertIn(mr.display_path(str(failed_path)) + ': injected rollback failure',
                                      stderr.getvalue().splitlines())
                        for path, original in originals.items():
                            if path != failed_path:
                                self.assertEqual(path.read_bytes(), original)

    def test_confirm_decision_section_exact_byte_limit(self):
        self.add()
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下')
        item = self.decision(findingIds=['F1'])
        self.add_decisions(item)
        plan = self.call('prompts', self.iter)
        text = Path(plan['reviewers'][0]['prompt']).read_text()
        section = text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n') + '\n'
        padding = 8192 - len(section.encode())
        source = self.root / 'sized.json'
        for delta in (-1, 0, 1):
            self.call('decisions', self.run, 'remove', self.read_json(self.run / 'decisions.json')['decisions'][0]['id'])
            self.write_json(source, dict(item, body=item['body'] + 'x' * (padding + delta)))
            self.call('decisions', self.run, 'add', '--input', source, code=1 if delta == 1 else 0)
            if delta == 1:
                self.assertIn('8192', self.last_stderr)
            else:
                plan = self.call('prompts', self.iter)
                text = Path(plan['reviewers'][0]['prompt']).read_text()
                section = text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n') + '\n'
                self.assertEqual(len(section.encode()), 8192 + delta)
                normal_size = len(section.encode())
                plan = self.call('prompts', self.iter, '--confirm')
                text = Path(plan['reviewers'][0]['prompt']).read_text()
                section = text[text.index('## 異議を出してよい方針'):text.index('レビュー対象（')].rstrip('\n') + '\n'
                self.assertLess(len(section.encode()), normal_size)
                self.assertIn(item['body'] + 'x' * (padding + delta), section)
        saved = (self.iter / 'prompts.json').read_bytes()
        self.write_json(source, dict(item, body=item['body'] + 'x' * padding))
        self.call('decisions', self.run, 'add', '--input', source)
        value = self.read_json(self.run / 'decisions.json')
        value['decisions'][0]['body'] += 'x'
        self.write_json(self.run / 'decisions.json', value)
        self.call('prompts', self.iter, '--confirm', code=1)
        self.assertIn('decisions section is 8193 bytes', self.last_stderr)
        self.assertEqual((self.iter / 'prompts.json').read_bytes(), saved)

    def test_confirm_stats_invalid_flags_and_disabled(self):
        self.call('prompts', self.iter, '--confirm')
        plan = self.read_json(self.iter / 'prompts.json')
        for flag in (None, 0, 1, 'true', []):
            with self.subTest(flag=flag):
                self.write_json(self.iter / 'prompts.json', dict(plan, confirm=flag))
                self.call('review', self.iter, code=1)
                self.assertIn('invalid prompts.json confirm', self.last_stderr)
                result = self.stats_gate()
                self.assertIn('prompts.json: invalid prompts.json confirm', result['statsError'])
                self.assertEqual(self.stats_rows(), [])
        path = self.iter / 'prompts.json'
        for content in ('[]', '{broken', None):
            with self.subTest(content=content):
                path.unlink()
                if content is None:
                    path.symlink_to(self.root / 'missing-prompts')
                else:
                    path.write_text(content)
                result = self.stats_gate()
                self.assertIn(str(path) + ': ', result['statsError'])
                self.assertEqual(self.stats_rows(), [])
        self.env['MR_NO_STATS'] = '1'
        self.assertNotIn('statsError', self.stats_gate())

    def test_confirm_gate_branches_and_rules(self):
        self.ready_diff()
        self.call('prompts', self.iter, '--confirm')
        (self.repo / 'a.txt').write_text('original\n')
        self.call('fixdiff', self.iter)
        self.assertEqual(self.stats_gate()['next'], 'finish')
        (self.repo / 'a.txt').write_text('fixed\n')
        task = self.root / 'task.md'
        task.write_text('修正する')
        self.call('task', self.iter, '--input', task)
        self.call('fixdiff', self.iter)
        self.call('fixdiff', self.iter, '--after-check')
        self.fake('jev-guard', "print('候補なし')\n")
        self.assertEqual(self.call('rules', self.iter)['status'], 'clear')
        for verdict, code, next_step in [
                (self.verdict(), 0, 'caller_decision'),
                (self.verdict(verdict='skippable', reviewPrompt='確認'), 0, 'caller_decision'),
                ({}, 1, 'rereview'), ({}, 0, 'rereview'), ({}, 2, 'awaiting_instruction')]:
            self.fake_gate(verdict, code)
            self.assertEqual(self.stats_gate(code=2 if code == 2 else 0)['next'], next_step)
            self.assertIs(self.stats_rows()[-1]['confirm'], True)
        (self.bin / 'jev-guard').unlink()
        self.assertEqual(self.stats_gate()['next'], 'rereview')
        for number in range(2, 6):
            self.call('prompts', self.run / f'iter-{number}')
        self.assertEqual(self.stats_gate()['next'], 'limit')
        (self.iter / 'fix.diff').write_text('改変')
        self.assertEqual(self.stats_gate()['next'], 'abort')
        self.assertTrue(all(row['confirm'] for row in self.stats_rows()))

    def test_confirm_target_scope_and_proximity_match_rereview(self):
        self.changed_repository('--path', 'a.txt', '--diff-budget', '1')
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('修正\n')
        (self.repo / 'outside.txt').write_text('範囲外の修正\n')
        self.call('fixdiff', self.iter)
        second = self.run / 'iter-2'
        self.call('prompts', second)
        expected = [(second / name).read_bytes() for name in ('target.diff', 'target.json')]
        self.call('prompts', second, '--confirm')
        self.assertEqual([(second / name).read_bytes() for name in ('target.diff', 'target.json')], expected)
        self.assertIn('outside.txt', (second / 'target.json').read_text())
        self.fake('claude', 'print(' + repr(self.report(1, path='a.txt') + self.report(7, path='a.txt')) + ')')
        self.call('review', second)
        findings = self.call('collect', second)['findings']
        self.assertEqual({i['line']: i['nearPreviousFix'] for i in findings}, {1: True, 7: False})

    def test_confirm_non_git_copy_and_no_head(self):
        (self.repo / 'a.txt').write_text('元の本文\n')
        self.call('prompts', self.iter, '--confirm')
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('修正後の本文\n')
        self.call('fixdiff', self.iter)
        self.assertEqual(self.stats_gate()['next'], 'rereview')
        second = self.run / 'iter-2'
        self.call('prompts', second)
        expected = (second / 'claude.prompt.md').read_bytes()
        self.call('prompts', second, '--confirm')
        self.assertEqual((second / 'claude.prompt.md').read_bytes(), expected)
        self.git('init', '-b', 'main')
        root = self.root / 'no-head'
        self.call('init', root, '--cwd', self.repo, '--path', '.')
        self.call('prompts', root / 'iter-1', '--confirm')
        (self.repo / 'a.txt').write_text('HEAD 不在の再レビュー本文\n')
        second = root / 'iter-2'
        self.call('prompts', second)
        names = ('target.json', 'claude.prompt.md')
        expected = [(second / name).read_bytes() for name in names]
        self.assertIn('HEAD 不在の再レビュー本文', expected[1].decode())
        self.call('prompts', second, '--confirm')
        self.assertEqual([(second / name).read_bytes() for name in names], expected)
        self.assertEqual(self.read_json(root / 'run.json')['confirmIterations'], [1, 2])

    def test_confirm_base_scope_and_next_normal_settings(self):
        self.repository()
        self.git('checkout', '-b', 'topic')
        (self.repo / 'a.txt').write_text('コミット済み\n')
        self.git('commit', '-am', 'topic')
        self.initialize('--ja-review', '--ja-skill', self.ja_skill())
        self.assertEqual(self.read_json(self.run / 'run.json')['mode'], 'base')
        self.call('prompts', self.iter)
        (self.repo / 'extra.txt').write_text('未コミット\n')
        second = self.run / 'iter-2'
        # 確認回の作り直しで前回の ja-review の成果物を消すことを確かめるため、通常回で作っておく。
        self.call('prompts', second, '--ja-review')
        self.assertTrue((second / 'ja-review').is_dir())
        expected = (second / 'claude.prompt.md').read_bytes()
        plan = self.call('prompts', second, '--confirm')
        self.assertEqual([j['source'] for j in plan['reviewers']],
                         ['claude-general', 'codex-general', 'agy-general', 'claude-bug-hunt', 'claude-test-quality'])
        self.assertEqual((second / 'claude.prompt.md').read_bytes(), expected)
        self.assertIn('コミット済み', expected.decode())
        self.assertIn('未コミット', expected.decode())
        self.assertFalse(any(j['source'] == 'ja-review' for j in plan['reviewers']))
        self.assertFalse((second / 'ja-review').exists())
        self.call('review', second)
        self.call('collect', second)
        # 確認回の後の通常回は、役割構成が確認前の設定に戻る。ja-review は2回目以降の既定では起動しないので明示する。
        plan = self.call('prompts', self.run / 'iter-3', '--ja-review')
        self.assertEqual([j['source'] for j in plan['reviewers']],
                         ['claude-general', 'codex-general', 'agy-general', 'claude-pattern-consistency',
                          'claude-naming-symmetry', 'ja-review'])
        self.assertIs(plan['confirm'], False)
        self.assertEqual(self.read_json(self.run / 'run.json')['confirmIterations'], [2])
        self.assertFalse((second / 'ja-review').exists())

    def test_confirm_all_cli_missing_preserves_count(self):
        for cli in ('claude', 'codex'):
            (self.bin / cli).unlink()
        original = (self.run / 'run.json').read_bytes()
        self.call('prompts', self.iter, '--confirm', code=1)
        self.assertIn('no installed reviewer selected', self.last_stderr)
        self.assertEqual((self.run / 'run.json').read_bytes(), original)
        self.assertFalse((self.iter / 'prompts.json').exists())

    def test_init_refuses_leftover_decisions(self):
        for kind in ('file', 'link', 'dangling', 'markdown', 'markdown-link', 'markdown-dangling'):
            with self.subTest(kind=kind):
                root = self.root / ('leftover-' + kind)
                root.mkdir()
                path = root / ('decisions.md' if kind.startswith('markdown') else 'decisions.json')
                target = self.root / ('target-' + kind)
                if kind == 'file':
                    path.write_text('{}')
                elif kind != 'markdown':
                    if kind in ('link', 'markdown-link'):
                        target.write_text('{}')
                    path.symlink_to(target)
                if kind == 'markdown':
                    (root / 'decisions.md').write_text('old decisions')
                self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
                self.assertIn('review already initialized', self.last_stderr)
                self.assertFalse((root / 'run.json').exists())
                self.assertFalse((root / 'findings.json').exists())
                if kind == 'markdown':
                    self.assertEqual((root / 'decisions.md').read_text(), 'old decisions')
                elif not kind.startswith('markdown'):
                    self.assertFalse((root / 'decisions.md').exists())
                self.assertEqual(path.is_symlink(), kind not in ('file', 'markdown'))
                if path.is_symlink():
                    self.assertEqual(path.readlink(), target)
                if kind == 'file':
                    self.assertEqual(path.read_text(), '{}')
                if kind in ('link', 'markdown-link'):
                    self.assertEqual(target.read_text(), '{}')

    def test_decisions_refuses_links_without_changing_state(self):
        self.add_decisions(self.decision())
        path = self.run / 'decisions.json'
        target = self.root / 'linked-decisions.json'
        path.rename(target)
        source = self.root / 'new-decision.json'
        self.write_json(source, self.decision(body='別の方針'))
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                if dangling:
                    target.unlink()
                path.symlink_to(target)
                before = {p: p.read_bytes() for p in
                          (self.run / 'run.json', self.run / 'decisions.md')}
                original = target.read_bytes() if target.exists() else None
                for args in [('decisions', self.run, 'add', '--input', source),
                             ('decisions', self.run, 'remove', 'D1'),
                             ('decisions', self.run, 'render'), ('prompts', self.iter)]:
                    with self.subTest(args=args):
                        self.call(*args, code=1)
                        self.assertEqual(self.last_stderr.strip(),
                                         mr.display_path(str(path)) + ': decisions file must not be a link')
                        self.assertTrue(path.is_symlink())
                        self.assertEqual(path.readlink(), target)
                        self.assertEqual(target.read_bytes() if target.exists() else None, original)
                        self.assertEqual({p: p.read_bytes() for p in before}, before)
                output = self.stats_gate()
                self.assertEqual(output['statsError'],
                                 mr.display_path(str(path)) + ': decisions file must not be a link')
                self.assertEqual(self.stats_rows(), [])
                path.unlink()

    def test_decisions_and_ledger_tie_break_numeric_ids(self):
        self.add(id='F1')
        self.add(id='F01', problem='先頭ゼロ')
        self.add(id='F001', problem='先頭ゼロ2桁')
        text = (self.run / 'ledger.md').read_text()
        with self.subTest(render=True):
            self.assertLess(text.index('ID: F01 |'), text.index('ID: F1 |'))
            self.assertLess(text.index('ID: F001 |'), text.index('ID: F01 |'))
        for seed in ('0', '1', '2'):
            with self.subTest(seed=seed):
                self.env['PYTHONHASHSEED'] = seed
                item = self.decision(findingIds=['F1', 'F01', 'F001'])
                self.assertEqual(self.add_decisions(item)['ids'], ['D1'])
                self.assertEqual(self.read_json(self.run / 'decisions.json')['decisions'][0]['findingIds'],
                                 ['F001', 'F01', 'F1'])
                self.assertEqual(self.add_decisions(dict(item, findingIds=['F001', 'F01', 'F1']))['ids'], ['D1'])
                self.assertEqual(len(self.read_json(self.run / 'decisions.json')['decisions']), 1)

    def test_standing_decisions_examples(self):
        a, b = self.decision(), self.decision(type='triage')
        path = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(path.unlink, missing_ok=True)
        self.write_json(path, a)
        probe = self.root / 'limit-probe'
        self.call('init', probe, '--cwd', self.repo, '--path', '.')
        jobs = self.call('prompts', probe / 'iter-2')['reviewers']
        text = Path(jobs[0]['prompt']).read_text()
        size = len(text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n').encode()) + 1
        path.unlink()
        exact = dict(a, body=a['body'] + 'x' * (mr.DECISIONS_MAX_BYTES - size))
        overflow = dict(exact, body=exact['body'] + 'x')
        half = dict(a, body='x' * 4000)
        u, p, both = ['user'], ['project'], ['user', 'project']
        cases = [
            (None, None, [], None), ([], None, [], None),
            (a, None, [(a, u)], None), (None, a, [(a, p)], None),
            ([a, b], None, [(a, u), (b, u)], None),
            (a, b, [(a, u), (b, p)], None), (a, a, [(a, both)], None),
            ([a, a], [a, b], [(a, both), (b, p)], None),
            ([b, a], [a, b], [(b, both), (a, both)], None),
            (a, dict(a, reason='別の理由'), [(a, u), (dict(a, reason='別の理由'), p)], None),
            (a, dict(reversed(list(a.items()))), [(a, both)], None),
            (b, None, [(b, u)], None), (a, [b, {}], [], 'project[1]'),
            ('{', a, [], 'user'), (a, dict(a, findingIds=[]), [], 'project[0]'),
            (dict(a, extra=1), None, [], 'user[0]'), (exact, None, [(exact, u)], None),
            (overflow, None, [], 'limit'),
            (half, dict(half, reason='別の理由'), [], 'limit'),
            ('{', 'directory', [], 'disabled')]
        paths = [Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json',
                 self.repo / '.multi-review/decisions.json']
        for number, (user, project, expected, error) in enumerate(cases):
            with self.subTest(case=number):
                for path, value in zip(paths, (user, project)):
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink(missing_ok=True)
                    if value is not None:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if value == 'directory':
                            path.mkdir()
                        else:
                            path.write_text(value if isinstance(value, str) else json.dumps(value))
                root = self.root / f'example-{number}'
                disabled = error == 'disabled'
                result = self.call('init', root, '--cwd', self.repo, '--path', '.',
                                   *(['--no-standing-decisions'] if disabled else []),
                                   code=1 if error and not disabled else 0)
                if error and not disabled:
                    if error == 'limit':
                        self.assertIn('decisions section is', self.last_stderr)
                        for path, value in zip(paths, (user, project)):
                            if value is not None:
                                self.assertIn(str(path), self.last_stderr)
                    else:
                        source, _, index = error.partition('[')
                        self.assertIn(str(paths[0 if source == 'user' else 1]) +
                                      ('[' + index if index else ''), self.last_stderr)
                    self.assertEqual(set(x.name for x in root.iterdir()), {'.mr.lock'})
                    continue
                self.assertEqual(result['standingDecisions']['count'], len(expected))
                self.assertEqual(result['standingDecisions']['sources'], [] if disabled else [
                    {'source': source, 'path': str(path), 'ids': [f'D{i}' for i, (_, sources)
                     in enumerate(expected, 1) if source in sources]}
                    for source, path, value in zip(('user', 'project'), paths, (user, project))
                    if value is not None])
                self.assertEqual({k: v for k, v in result.items() if k != 'standingDecisions'},
                                 self.read_json(root / 'run.json'))
                if not expected:
                    self.assertFalse((root / 'decisions.json').exists())
                    self.assertFalse((root / 'decisions.md').exists())
                    continue
                self.assertEqual(result['decisionSequence'], len(expected))
                self.assertEqual(self.read_json(root / 'decisions.json')['decisions'], [
                    dict(item, id=f'D{i}', iteration=1, findingIds=[], sources=sources)
                    for i, (item, sources) in enumerate(expected, 1)])
                source = self.root / 'decisions-input.json'
                self.write_json(source, [item for item, _ in expected])
                before = self.read_json(root / 'decisions.json')
                self.assertEqual(self.call('decisions', root, 'add', '--input', source)['ids'],
                                 [f'D{i}' for i in range(1, len(expected) + 1)])
                self.assertEqual(self.read_json(root / 'decisions.json'), before)
                text = (root / 'decisions.md').read_text()
                for i, (item, sources) in enumerate(expected, 1):
                    label = {('user',): '出所: 利用者共通',
                             ('project',): '出所: プロジェクト',
                             ('user', 'project'): '出所: 利用者共通・プロジェクト'}[tuple(sources)]
                    self.assertIn(f"- D{i}（記録: iter-1、" + label +
                                  '）' + item['body'].replace('\n', '\n  '), text)
                jobs = self.call('prompts', root / 'iter-1')['reviewers']
                self.assertEqual('## 決定事項' in Path(jobs[0]['prompt']).read_text(),
                                 any(item['type'] == 'policy' for item, _ in expected))

    def test_standing_decisions_configuration_and_links(self):
        fallback = Path(self.env['HOME']) / '.config/multi-review/decisions.json'
        fallback.parent.mkdir(parents=True)
        self.write_json(fallback, self.decision(body='HOME の決定'))
        configured = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        configured.parent.mkdir(parents=True)
        configured.symlink_to(fallback)
        for index, xdg in enumerate((None, '', str(configured.parents[1]), 'relative')):
            with self.subTest(xdg=xdg):
                if xdg is None:
                    self.env.pop('XDG_CONFIG_HOME', None)
                else:
                    self.env['XDG_CONFIG_HOME'] = xdg
                root = self.root / f'config-{index}'
                result = self.call('init', root, '--cwd', self.repo, '--path', '.')
                expected = configured if xdg and Path(xdg).is_absolute() else fallback
                self.assertEqual(result['standingDecisions']['sources'][0]['path'], str(expected))
                self.assertEqual(self.read_json(root / 'decisions.json')['decisions'][0]['body'], 'HOME の決定')
        self.env['XDG_CONFIG_HOME'] = str(configured.parents[1])
        configured.unlink()
        root = self.root / 'configured-absent'
        result = self.call('init', root, '--cwd', self.repo, '--path', '.')
        self.assertEqual(result['standingDecisions'], {'count': 0, 'sources': []})
        self.assertFalse((root / 'decisions.json').exists())
        configured.symlink_to(self.root / 'missing')
        self.call('init', self.root / 'broken-link', '--cwd', self.repo, '--path', '.', code=1)
        self.assertIn(str(configured), self.last_stderr)
        self.assertEqual({p.name for p in (self.root / 'broken-link').iterdir()}, {'.mr.lock'})
        project = self.repo / '.multi-review/decisions.json'
        project.parent.mkdir()
        configured.unlink()
        project.symlink_to(fallback)
        root = self.root / 'project-link'
        result = self.call('init', root, '--cwd', self.repo, '--path', '.')
        self.assertEqual(result['standingDecisions']['sources'],
                         [{'source': 'project', 'path': str(project), 'ids': ['D1']}])
        self.assertEqual(self.read_json(root / 'decisions.json')['decisions'][0]['body'], 'HOME の決定')
        project.unlink()
        project.symlink_to(self.root / 'missing')
        root = self.root / 'project-broken-link'
        self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
        self.assertIn(str(project), self.last_stderr)
        self.assertEqual({p.name for p in root.iterdir()}, {'.mr.lock'})
        project.unlink()
        launcher = """import pwd,runpy,sys
from unittest.mock import patch
sys.argv = sys.argv[1:]
with patch.object(pwd, 'getpwuid', side_effect=KeyError('no home')):
    runpy.run_path(sys.argv[0], run_name='__main__')
"""
        for home in ('relative', '', None):
            for has_project in (False, True):
                with self.subTest(home=home, project=has_project):
                    if has_project:
                        self.write_json(project, self.decision())
                    else:
                        project.unlink(missing_ok=True)
                    env = dict(self.env, XDG_CONFIG_HOME='')
                    if home is None:
                        env.pop('HOME', None)
                    else:
                        env['HOME'] = home
                    root = self.root / f'home-{home}-{has_project}'
                    result = subprocess.run([sys.executable, '-c', launcher, str(CLI), 'init',
                                             str(root), '--cwd', str(self.repo), '--path', '.',
                                             '--ja-skill', str(self.root / 'ja-skill')],
                                            cwd=self.repo, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)['standingDecisions'],
                                     {'count': 1, 'sources': [{'source': 'project', 'path': str(project),
                                       'ids': ['D1']}]} if has_project else {'count': 0, 'sources': []})
                    if has_project:
                        self.assertEqual(self.read_json(root / 'decisions.json')['decisions'],
                                         [dict(self.decision(), id='D1', iteration=1,
                                               findingIds=[], sources=['project'])])
                    else:
                        self.assertFalse((root / 'decisions.json').exists())
        self.assertEqual(self.read_json(fallback), self.decision(body='HOME の決定'))

    def test_standing_decisions_invalid_inputs_and_retry(self):
        path = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir()
        a = self.decision()
        bad = [None, True, 1, 'text', [], {}, dict(a, id='D1'), dict(a, iteration=1),
               dict(a, sources=['user']), dict(a, findingIds=['F1'])]
        for key in ('type', 'body', 'reason'):
            bad.extend(({k: v for k, v in a.items() if k != key},
                        dict(a, **{key: ' \n'}), dict(a, **{key: []})))
        bad.append(dict(a, type='unknown'))
        root = self.root / 'retry'
        for value in bad:
            with self.subTest(value=value):
                self.write_json(path, [a, value, a])
                self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
                self.assertIn(str(path) + '[1]', self.last_stderr)
                self.assertEqual(set(p.name for p in root.iterdir()), {'.mr.lock'})
        for value in (None, 1, 'text'):
            self.write_json(path, value)
            self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
            self.assertIn(str(path) + '[0]', self.last_stderr)
            self.assertEqual({p.name for p in root.iterdir()}, {'.mr.lock'})
        for text in ('', ' ', '{', '{"type":"policy","type":"triage"}', 'NaN', '\ufeff' + json.dumps(a)):
            path.write_text(text)
            self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
            self.assertIn(str(path) + ': ', self.last_stderr)
            self.assertNotIn(str(path) + '[', self.last_stderr)
        path.write_bytes(b'\xff')
        self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
        self.assertIn(str(path), self.last_stderr)
        path.unlink()
        path.mkdir()
        self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
        self.assertIn(str(path), self.last_stderr)
        path.rmdir()
        self.write_json(path, a)
        self.call('init', root, '--cwd', self.repo, '--path', '.')
        self.assertEqual(self.read_json(root / 'decisions.json')['decisions'][0]['id'], 'D1')

    def test_standing_decisions_scopes(self):
        self.repository()
        path = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir()
        self.write_json(path, self.decision())
        sub = self.repo / 'sub'
        sub.mkdir()
        (sub / '.multi-review').mkdir()
        self.write_json(sub / '.multi-review/decisions.json', {'invalid': True})
        for index, (options, mode) in enumerate(((('--path', '../a.txt'), 'paths'), ((), 'uncommitted'))):
            root = self.root / f'scope-{index}'
            result = self.call('init', root, '--cwd', sub, *options)
            self.assertEqual(result['mode'], mode)
            self.assertEqual(result['standingDecisions']['sources'][0]['path'], str(path))
        self.git('add', '.')
        self.git('commit', '-m', 'standing decisions')
        self.git('checkout', '-b', 'topic')
        (self.repo / 'a.txt').write_text('topic\n')
        self.git('commit', '-am', 'topic')
        result = self.call('init', self.root / 'base', '--cwd', sub)
        self.assertEqual(result['mode'], 'base')
        self.assertEqual(result['standingDecisions']['count'], 1)

    def test_standing_decisions_prompts_receipts_and_remove(self):
        a, b = self.decision(), self.decision(type='triage', body='常設の基準')
        path = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir()
        self.write_json(path, [a, b])
        (self.repo / 'ja.txt').write_text('日本語の本文\n')
        self.run = self.root / 'standing-run'
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', '--ja-review', '--ja-skill', self.ja_skill())
        before = (self.run / 'decisions.json').read_bytes()
        self.assertEqual(self.add_decisions([a, b])['ids'], ['D1', 'D2'])
        self.assertEqual((self.run / 'decisions.json').read_bytes(), before)
        self.add()
        for iteration, options in ((1, ()), (2, ('--ja-review',))):
            jobs = self.call('prompts', self.run / f'iter-{iteration}', '--reconsider', 'F1', *options)['reviewers']
            self.assertTrue(any(j['source'].startswith('ja-review') for j in jobs))
            for job in jobs:
                text = Path(job['prompt']).read_text()
                self.assertIn('出所: プロジェクト', text)
                self.assertEqual('常設の基準' in text, iteration > 1)
        saved = path.read_bytes()
        self.call('decisions', self.run, 'remove', 'D1')
        self.assertEqual(path.read_bytes(), saved)
        self.call('decisions', self.run, 'render')
        self.assertEqual(self.add_decisions(a)['ids'], ['D3'])
        self.assertNotIn('sources', self.read_json(self.run / 'decisions.json')['decisions'][-1])
        source = self.root / 'invalid-source.json'
        self.write_json(source, dict(a, sources=['user']))
        self.call('decisions', self.run, 'add', '--input', source, code=1)
        self.assertIn('invalid decision input fields', self.last_stderr)
        self.call('init', self.root / 'next-run', '--cwd', self.repo, '--path', '.')
        self.assertEqual(self.read_json(self.root / 'next-run/decisions.json')['decisions'][0]['id'], 'D1')
        path.write_text('{')
        self.call('decisions', self.run, 'render')
        self.call('prompts', self.run / 'iter-2')
        for sources in ([], ['unknown'], ['user', 'user'], ['project', 'user'], 'user', [False]):
            value = self.read_json(self.run / 'decisions.json')
            value['decisions'][0]['sources'] = sources
            self.write_json(self.run / 'decisions.json', value)
            self.call('decisions', self.run, 'render', code=1)
            self.assertIn('invalid decision sources', self.last_stderr)

    def test_standing_decisions_init_save_failures(self):
        path = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir()
        self.write_json(path, self.decision())
        for name in ('run.json', 'findings.json', 'ledger.md', 'decisions.json', 'decisions.md'):
            with self.subTest(name=name):
                root = self.root / ('failure-' + name)
                self.fail_replacement(root / name, 'init', root, '--cwd', self.repo, '--path', '.')
                self.assertEqual(set(p.name for p in root.iterdir()), {'.mr.lock'})
                self.call('init', root, '--cwd', self.repo, '--path', '.')
                before = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
                self.call('init', root, '--cwd', self.repo, '--path', '.', code=1)
                self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_standing_decisions_read_error_and_interrupted_init(self):
        path = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir()
        self.write_json(path, self.decision())
        for failure in ('read', 'interrupt', 'mkdir', 'unexpected', 'render', 'restore'):
            with self.subTest(failure=failure):
                root = self.root / failure
                if failure == 'restore':
                    root.mkdir()
                    (root / 'ledger.md').write_bytes(b'original ledger.md')
                    (root / 'iter-1').mkdir()
                    (root / 'iter-1/keep').write_bytes(b'keep')
                    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
                argv = ['mr', 'init', str(root), '--cwd', str(self.repo), '--path', '.']
                read, save, mkdir = mr.read_json, mr.save_json, mr.Path.mkdir
                def read_error(target):
                    if target == path:
                        raise PermissionError('injected read failure')
                    return read(target)
                def failing_save(target, value):
                    if target == root / 'decisions.json':
                        if failure == 'restore':
                            save(target, value)
                            raise OSError('injected save failure')
                        if failure == 'unexpected':
                            raise RuntimeError('injected unexpected failure')
                        raise KeyboardInterrupt
                    return save(target, value)
                def mkdir_error(target, *args, **kwargs):
                    if target == root / 'iter-1':
                        raise OSError('injected mkdir failure')
                    return mkdir(target, *args, **kwargs)
                if failure == 'render':
                    self.fake('jev-guard', "import sys\nfrom pathlib import Path\n"
                              "Path(sys.argv[sys.argv.index('--out')+1]).write_text('partial')\n"
                              "sys.exit('injected render failure')\n")
                with patch.object(sys, 'argv', argv), patch.dict(os.environ, self.env), \
                        patch.object(mr.signal, 'signal'), redirect_stderr(io.StringIO()) as stderr, \
                        patch.object(mr, 'read_json', read_error if failure == 'read' else read), \
                        patch.object(mr, 'save_json', failing_save if failure in ('interrupt', 'unexpected', 'restore') else save), \
                        patch.object(mr.Path, 'mkdir', mkdir_error if failure == 'mkdir' else mkdir):
                    if failure == 'unexpected':
                        with self.assertRaisesRegex(RuntimeError, 'injected unexpected failure'):
                            mr.main()
                    else:
                        self.assertEqual(mr.main(), 1)
                if failure == 'render':
                    (self.bin / 'jev-guard').unlink()
                if failure != 'unexpected':
                    self.assertIn(str(path) if failure == 'read' else
                                  'interrupted' if failure == 'interrupt' else
                                  'injected render failure' if failure == 'render' else
                                  'injected save failure' if failure == 'restore' else
                                  'injected mkdir failure', stderr.getvalue())
                if failure == 'restore':
                    self.assertEqual({p: p.read_bytes() for p in root.rglob('*')
                                      if p.is_file() and p.name != '.mr.lock'}, before)
                    self.assertEqual({p.name for p in root.iterdir()},
                                     {'.mr.lock', 'ledger.md', 'iter-1'})
                    self.assertTrue((root / 'iter-1').is_dir())
                else:
                    self.assertEqual(set(p.name for p in root.iterdir()), {'.mr.lock'})
                self.call('init', root, '--cwd', self.repo, '--path', '.')

    def test_standing_decisions_source_metadata_counts_toward_limit(self):
        path = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        project = self.repo / '.multi-review/decisions.json'
        path.parent.mkdir(parents=True)
        project.parent.mkdir()
        a = self.decision(type='triage', body='日本語\n次の行')
        self.addCleanup(path.unlink, missing_ok=True)
        self.write_json(path, a)
        probe = self.root / 'limit-probe'
        self.call('init', probe, '--cwd', self.repo, '--path', '.')
        jobs = self.call('prompts', probe / 'iter-2')['reviewers']
        text = Path(jobs[0]['prompt']).read_text()
        size = len(text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n').encode()) + 1
        path.unlink()
        for index, (delta, duplicate) in enumerate(((-1, False), (0, False), (1, False), (0, True))):
            with self.subTest(delta=delta, duplicate=duplicate):
                item = dict(a, body=a['body'] + 'x' * (mr.DECISIONS_MAX_BYTES - size + delta))
                self.write_json(path, [item, item])
                if duplicate:
                    self.write_json(project, item)
                root = self.root / f'limit-{index}'
                self.call('init', root, '--cwd', self.repo, '--path', '.',
                          code=1 if delta > 0 or duplicate else 0)
                if delta > 0 or duplicate:
                    self.assertIn(str(project if duplicate else path) + ':', self.last_stderr)
                    self.assertIn('decisions section is', self.last_stderr)
                    self.assertEqual(set(p.name for p in root.iterdir()), {'.mr.lock'})
                else:
                    self.assertEqual(len(self.read_json(root / 'decisions.json')['decisions']), 1)
                    jobs = self.call('prompts', root / 'iter-2')['reviewers']
                    text = Path(jobs[0]['prompt']).read_text()
                    section = text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n') + '\n'
                    self.assertEqual(len(section.encode()), mr.DECISIONS_MAX_BYTES + delta)

    def test_decisions_add_remove_and_receipts_across_iterations(self):
        self.add()
        self.add(problem='別の指摘')
        ledger = (self.run / 'findings.json').read_bytes()
        item = self.decision(findingIds=['F2', 'F1', 'F1'])
        self.assertEqual(self.add_decisions([item, item]), {'ids': ['D1', 'D1']})
        saved = self.read_json(self.run / 'decisions.json')
        self.assertEqual(saved, {'reviewId': self.run.name, 'decisions': [dict(
            item, id='D1', iteration=1, findingIds=['F1', 'F2'])]})
        self.assertEqual((self.run / 'findings.json').read_bytes(), ledger)
        self.call('prompts', self.run / 'iter-2')
        item['findingIds'] = ['F1', 'F2']
        self.assertEqual(self.add_decisions(item)['ids'], ['D1'])
        self.assertEqual(self.read_json(self.run / 'decisions.json')['decisions'][0]['iteration'], 1)
        source = self.root / 'reordered.json'
        source.write_text(json.dumps(dict(reversed(list(item.items())))))
        self.assertEqual(self.call('decisions', self.run, 'add', '--input', source)['ids'], ['D1'])
        self.assertEqual(self.call('decisions', self.run, 'remove', 'D1', 'D1')['ids'], ['D1'])
        self.assertIn('決定事項なし', (self.run / 'decisions.md').read_text())
        self.assertEqual(self.add_decisions(item)['ids'], ['D2'])
        self.assertEqual(self.read_json(self.run / 'decisions.json')['decisions'][0]['iteration'], 2)
        self.assertEqual(self.add_decisions(self.decision())['ids'], ['D3'])
        self.assertEqual(self.call('decisions', self.run, 'remove', 'D3', 'D2')['ids'], ['D2', 'D3'])

    def test_decisions_empty_legacy_state_and_render(self):
        self.assertEqual(self.call('decisions', self.run, 'render'), {'ids': []})
        self.assertIn('決定事項なし', (self.run / 'decisions.md').read_text())
        self.assertEqual(self.add_decisions([])['ids'], [])
        item = self.decision()
        self.assertEqual(self.add_decisions(item)['ids'], ['D1'])
        self.assertEqual(self.add_decisions(dict(item, findingIds=[]))['ids'], ['D1'])
        self.fake('jev-guard', "raise SystemExit('decision render must not use jev-guard')")
        (self.run / 'decisions.md').unlink()
        self.call('decisions', self.run, 'render')
        self.assertIn(item['body'], (self.run / 'decisions.md').read_text())

    def test_decisions_invalid_inputs_are_all_or_nothing(self):
        self.add_decisions(self.decision())
        paths = [self.run / name for name in ('run.json', 'findings.json', 'decisions.json', 'decisions.md')]
        saved = [p.read_bytes() for p in paths]
        valid = self.decision()
        bad = [(v, 'invalid decision input fields') for v in
               (None, True, 1, 'text', [], {}, dict(valid, id='D9'),
                dict(valid, iteration=2), dict(valid, extra=0))]
        bad.extend((dict(valid, type=v), 'invalid decision strings') for v in ('other', []))
        bad.extend((dict(valid, findingIds=v), 'invalid decision findingIds')
                   for v in (None, 'F1', [{}], ['F99']))
        for key in ('type', 'body', 'reason'):
            bad.append(({k: v for k, v in valid.items() if k != key}, 'invalid decision input fields'))
            bad.extend((dict(valid, **{key: v}), 'invalid decision strings') for v in ('', ' \n', 1))
        source = self.root / 'bad-decisions.json'
        for value, reason in bad:
            with self.subTest(value=value):
                self.write_json(source, [dict(valid, body='未登録の決定'), value])
                self.call('decisions', self.run, 'add', '--input', source, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual([p.read_bytes() for p in paths], saved)
        for text, reason in [('', 'Expecting value'), ('{', 'Expecting property name'),
                             ('{"type":"policy","type":"triage"}', 'duplicate JSON key'),
                             ('NaN', 'invalid JSON number')]:
            with self.subTest(text=text):
                source.write_text(text)
                self.call('decisions', self.run, 'add', '--input', source, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual([p.read_bytes() for p in paths], saved)
        for argv, reason in [(('add',), '--input required for add'),
                             (('add', '--input', self.root / 'missing'), 'No such file'),
                             (('add', 'D1'), 'IDs are only for remove'),
                             (('remove',), 'decision IDs required'),
                             (('remove', 'D1', 'D99'), 'unknown decision ID'),
                             (('remove', 'D99'), 'unknown decision ID'),
                             (('remove', 'D1', '--input', source), '--input is only for add'),
                             (('render', 'D1'), 'IDs are only for remove'),
                             (('render', '--input', source), '--input is only for add')]:
            with self.subTest(argv=argv):
                self.call('decisions', self.run, *argv, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual([p.read_bytes() for p in paths], saved)

    def test_decisions_sequence_does_not_reuse_removed_ids(self):
        for n in range(10):
            self.add(problem=f'指摘{n}')
        items = [dict(self.decision(), body=f'方針{n}', findingIds=['F10', 'F2', 'F2']) for n in range(10)]
        self.assertEqual(self.add_decisions(items)['ids'], [f'D{n}' for n in range(1, 11)])
        self.assertEqual(self.add_decisions(list(reversed(items)))['ids'], [f'D{n}' for n in range(10, 0, -1)])
        text = (self.run / 'decisions.md').read_text()
        self.assertEqual(self.read_json(self.run / 'decisions.json')['decisions'][0]['findingIds'], ['F2', 'F10'])
        self.assertIn('関連: F2, F10', text)
        self.assertLess(text.index('D9（'), text.index('D10（'))
        self.call('decisions', self.run, 'remove', 'D10')
        self.assertEqual(self.add_decisions(items[-1])['ids'], ['D11'])
        for finding_id in ['F1²', 'F1a', 'BUG-1']:
            self.add(id=finding_id, problem=finding_id)
        item = self.decision(findingIds=['F10', 'F1²', 'BUG-1', 'F2', 'F1a'])
        self.assertEqual(self.add_decisions(item)['ids'], ['D12'])
        self.assertEqual(self.read_json(self.run / 'decisions.json')['decisions'][-1]['findingIds'],
                         ['BUG-1', 'F1a', 'F1²', 'F2', 'F10'])
        self.assertIn('関連: BUG-1, F1a, F1², F2, F10', (self.run / 'decisions.md').read_text())
        self.assertEqual(self.add_decisions(dict(item, findingIds=list(reversed(item['findingIds']))))['ids'], ['D12'])

    def test_decisions_prompts_use_shared_section_before_target(self):
        self.changed_repository()
        self.add_decisions([self.decision(), dict(self.decision(), type='triage', body='具体例のない改名')])
        original = (self.run / 'run.json').read_bytes()
        for profile in mr.JOB_MODELS:
            if profile == 'ja-review':
                continue
            run = self.read_json(self.run / 'run.json')
            run['profile'] = profile
            # 専門役割6個の上限を超えない構成で、全役割を確かめる。
            for roles in [list(mr.DEFAULT_SPECIALISTS), *[[role] for role in mr.role_texts() if role != 'general']]:
                run['roles'] = roles
                self.write_json(self.run / 'run.json', run)
                jobs = self.call('prompts', self.iter)['reviewers']
                for job in jobs:
                    text = Path(job['prompt']).read_text()
                    self.assertIn('D1（', text)
                    self.assertNotIn('D2（', text)
                    self.assertNotIn('### 再報告しない基準', text)
                    self.assertLess(text.index(mr.report_format()), text.index('## 決定事項'))
                    self.assertLess(text.index('## 決定事項'), text.index('レビュー対象（'))
                    self.assertIn('入力・手順・結果', text)
                    self.assertIn('「問題:」', text)
                    comment = (self.run / 'decisions.md').read_text().splitlines()[0]
                    self.assertTrue(comment.startswith('<!-- mr が生成。'))
                    self.assertNotIn(comment, text)
        (self.run / 'run.json').write_bytes(original)
        self.add()
        self.add_decisions(self.decision(type='triage', body='再評価対象の基準', findingIds=['F1']))
        self.add_decisions(self.decision(body='再評価対象に関連する方針', findingIds=['F1']))
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '検討済み')
        second = self.run / 'iter-2'
        jobs = self.call('prompts', second)['reviewers']
        for job in jobs:
            text = Path(job['prompt']).read_text()
            self.assertIn('再評価対象の基準', text)
            self.assertIn('具体例のない改名', text)
            self.assertIn('検討済みのため再報告不要', text)
        self.call('prompts', second, '--reconsider', 'F1')
        for job in self.read_json(second / 'prompts.json')['reviewers']:
            text = Path(job['prompt']).read_text()
            self.assertNotIn('理由: 検討済み', text)
            self.assertNotIn('再評価対象の基準', text)
            self.assertIn('具体例のない改名', text)
            self.assertIn('D1（', text)
            self.assertIn('再評価対象に関連する方針', text)
        text = (self.run / 'decisions.md').read_text()
        self.assertTrue(text.startswith('<!-- mr が生成。編集は mr decisions add / remove で行う -->'))
        self.assertNotIn('指摘は出さない', text)
        self.assertLess(text.index('### 方針'), text.index('### 再報告しない基準'))

    def test_decisions_triage_only_is_omitted_from_first_prompts(self):
        self.add_decisions(dict(self.decision(), type='triage'))
        jobs = self.call('prompts', self.iter)['reviewers']
        self.assertTrue(all('## 決定事項' not in Path(j['prompt']).read_text() for j in jobs))
        text = (self.run / 'decisions.md').read_text()
        self.assertIn('### 再報告しない基準', text)
        self.assertNotIn('### 方針', text)
        jobs = self.call('prompts', self.run / 'iter-2')['reviewers']
        self.assertTrue(all('D1（' in Path(j['prompt']).read_text() for j in jobs))

    def test_decisions_changes_preserve_existing_artifacts(self):
        self.call('prompts', self.iter)
        self.call('review', self.iter)
        self.call('collect', self.iter)
        for name in ('task.json', 'fix-task.md', 'rules.json', 'gate.json', 'fixdiff.json', 'inventory.md'):
            (self.iter / name).write_text('existing artifact')
        saved = {p: p.read_bytes() for p in self.iter.rglob('*') if p.is_file()}
        for action in ('add', 'repeat', 'render', 'remove'):
            if action in ('add', 'repeat'):
                self.add_decisions(self.decision())
            elif action == 'render':
                self.call('decisions', self.run, 'render')
            else:
                self.call('decisions', self.run, 'remove', 'D1')
            self.assertEqual({p: p.read_bytes() for p in self.iter.rglob('*') if p.is_file()}, saved)

    def test_decisions_byte_limit_and_manual_overflow(self):
        self.add_decisions(self.decision())
        jobs = self.call('prompts', self.iter)['reviewers']
        text = Path(jobs[0]['prompt']).read_text()
        size = len(text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n').encode()) + 1
        self.call('decisions', self.run, 'remove', 'D1')
        item = dict(self.decision(), body=self.decision()['body'] + 'x' * (mr.DECISIONS_MAX_BYTES - size))
        self.assertEqual(self.add_decisions(item)['ids'], ['D2'])
        jobs = self.call('prompts', self.iter)['reviewers']
        text = Path(jobs[0]['prompt']).read_text()
        self.assertEqual(len(text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n').encode()) + 1, mr.DECISIONS_MAX_BYTES)
        self.assertEqual(self.add_decisions(item)['ids'], ['D2'])
        self.call('decisions', self.run, 'remove', 'D2')
        paths = [self.run / n for n in ('run.json', 'decisions.json', 'decisions.md')]
        saved = [p.read_bytes() for p in paths]
        source = self.root / 'overflow.json'
        self.write_json(source, dict(item, body=item['body'] + 'x'))
        self.call('decisions', self.run, 'add', '--input', source, code=1)
        self.assertIn('merge or reduce decisions in decisions.json', self.last_stderr)
        self.assertIn(str(mr.DECISIONS_MAX_BYTES), self.last_stderr)
        self.assertEqual([p.read_bytes() for p in paths], saved)
        self.write_json(source, dict(item, body=item['body'][:-1]))
        self.call('decisions', self.run, 'add', '--input', source)
        jobs = self.call('prompts', self.iter)['reviewers']
        text = Path(jobs[0]['prompt']).read_text()
        self.assertEqual(len(text[text.index('## 決定事項'):text.index('レビュー対象（')].rstrip('\n').encode()) + 1, mr.DECISIONS_MAX_BYTES - 1)
        value = self.read_json(self.run / 'decisions.json')
        value['decisions'][0]['reason'] += '日本語'
        self.write_json(self.run / 'decisions.json', value)
        original = (self.run / 'decisions.md').read_bytes()
        for argv in [('decisions', self.run, 'render'), ('prompts', self.iter)]:
            with self.subTest(argv=argv):
                self.call(*argv, code=1)
                self.assertIn('decisions section is', self.last_stderr)
                self.assertIn(str(mr.DECISIONS_MAX_BYTES), self.last_stderr)
                self.assertEqual((self.run / 'decisions.md').read_bytes(), original)

    def test_decisions_save_failures_and_lock(self):
        source = self.root / 'decision.json'
        self.write_json(source, self.decision())
        for target in ('decisions.json', 'run.json'):
            self.fail_replacement(self.run / target, 'decisions', self.run, 'add', '--input', source)
            self.assertFalse((self.run / 'decisions.json').exists())
            self.assertNotIn('decisionSequence', self.read_json(self.run / 'run.json'))
        self.add_decisions(self.decision())
        original = [(self.run / n).read_bytes() for n in ('decisions.json', 'run.json', 'decisions.md', 'findings.json')]
        for name in ('decisions.json', 'run.json'):
            self.fail_replacement(self.run / name, 'decisions', self.run, 'remove', 'D1')
            self.assertEqual([(self.run / n).read_bytes() for n in ('decisions.json', 'run.json', 'decisions.md', 'findings.json')], original)
        with (self.run / '.mr.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            for argv in [('render',), ('add', '--input', source), ('remove', 'D1')]:
                with self.subTest(argv=argv):
                    self.call('decisions', self.run, *argv, code=1)
                    self.assertIn('another command', self.last_stderr)
                    self.assertEqual([(self.run / n).read_bytes() for n in ('decisions.json', 'run.json', 'decisions.md', 'findings.json')], original)
        self.write_json(source, dict(self.decision(), body='次の決定'))
        self.fail_replacement(self.run / 'decisions.md', 'decisions', self.run, 'add', '--input', source)
        self.assertFalse((self.run / 'decisions.md').exists())
        self.call('decisions', self.run, 'render')
        self.assertIn('次の決定', (self.run / 'decisions.md').read_text())
        self.assertEqual(self.call('decisions', self.run, 'add', '--input', source)['ids'], ['D2'])
        self.assertIn('次の決定', (self.run / 'decisions.md').read_text())

    def test_decisions_ja_batches_share_header_and_budget(self):
        self.repository()
        (self.repo / 'ja.txt').write_text(('日本語' * 50 + '\n') * 1000)
        self.ja_initialize()
        self.add_decisions([self.decision(), dict(self.decision(), type='triage', body='再報告しない文言')])
        for directory, triage in [(self.iter, False), (self.run / 'iter-2', True)]:
            # 2 回目以降の ja-review は明示したときだけ起動する。
            options = ('--ja-review',) if triage else ()
            jobs = [j for j in self.call('prompts', directory, *options)['reviewers'] if j['source'] == 'ja-review']
            self.assertGreater(len(jobs), 1)
            for job in jobs:
                path = Path(job['prompt'])
                text = path.read_text()
                self.assertEqual('D2（' in text, triage)
                self.assertLess(text.index('校閲して\n'), text.index('## 決定事項'))
                self.assertLess(text.index('D1（'), text.index('=== FILE:'))
                self.assertIn('「理由:」', text)
                self.assertNotIn('「問題:」', text)
                self.assertLessEqual(path.stat().st_size, mr.JA_BATCH_LIMIT)
            self.assertIn('1000: ', ''.join(Path(j['prompt']).read_text() for j in jobs))

        reason = 'D1 の前提が崩れる。入力: 日本語。手順: 表示する。結果: 欠落する。'
        self.fake_agy(ja="print(" + repr('### low ja.txt:1\n- 分類: 表記\n- 原文: 日本語\n- 修正案: 直す\n- 理由: ' + reason) + ")")
        self.call('review', self.run / 'iter-2')
        findings = self.call('collect', self.run / 'iter-2')['findings']
        self.assertTrue(any(reason in item['problem'] for item in findings))

    def test_decisions_ja_exact_line_budget_and_header_overflow(self):
        self.repository()
        (self.repo / 'ja.txt').write_text('語\n')
        self.ja_initialize()
        self.add_decisions(self.decision())
        jobs = self.call('prompts', self.iter)['reviewers']
        path = Path(next(j['prompt'] for j in jobs if j['source'] == 'ja-review'))
        overhead = path.stat().st_size
        (self.repo / 'ja.txt').write_text('語' + 'x' * (mr.JA_BATCH_LIMIT - overhead) + '\n')
        self.call('prompts', self.iter)
        self.assertEqual(path.stat().st_size, mr.JA_BATCH_LIMIT)
        (self.repo / 'ja.txt').write_text('語' + 'x' * (mr.JA_BATCH_LIMIT - overhead + 1) + '\n')
        self.call('prompts', self.iter, code=1)
        self.assertIn('single ja line exceeds batch limit', self.last_stderr)
        run = self.read_json(self.run / 'run.json')
        template = Path(run['jaSkill']) / 'references/prompt.md'
        template.write_text('x' * (mr.JA_BATCH_LIMIT - 2))
        self.call('prompts', self.iter, code=1)
        self.assertIn('ja template with decisions exceeds batch limit', self.last_stderr)

    def test_decisions_corrupt_state_is_not_treated_as_empty(self):
        self.add_decisions(self.decision())
        path = self.run / 'decisions.json'
        value = self.read_json(path)
        item = value['decisions'][0]
        self.call('prompts', self.iter)
        prompts = (self.iter / 'prompts.json').read_bytes()
        markdown = (self.run / 'decisions.md').read_bytes()
        invalid = [(v, 'invalid decisions fields or identity') for v in
                   ([], dict(value, extra=1), dict(value, reviewId='different'), dict(value, decisions={}))]
        invalid.append((dict(value, decisions=[item, item]), 'invalid or duplicate decision ID'))
        for changes, reason in [({'id': 'D0'}, 'invalid or duplicate decision ID'),
                                ({'id': 'D2'}, 'invalid decision sequence'),
                                ({'id': []}, 'invalid or duplicate decision ID'),
                                ({'iteration': True}, 'invalid decision iteration'),
                                ({'iteration': 0}, 'invalid decision iteration'),
                                ({'iteration': 2}, 'invalid decision iteration'),
                                ({'type': 'unknown'}, 'invalid decision strings'),
                                ({'body': ''}, 'invalid decision strings'),
                                ({'reason': None}, 'invalid decision strings'),
                                ({'findingIds': ['F99']}, 'invalid decision findingIds'),
                                ({'findingIds': [False]}, 'invalid decision findingIds'),
                                ({'findingIds': {}}, 'invalid decision findingIds'),
                                ({'extra': 1}, 'invalid decision fields')]:
            invalid.append((dict(value, decisions=[dict(item, **changes)]), reason))
        invalid.append((dict(value, decisions=[{k: v for k, v in item.items() if k != 'body'}]),
                        'invalid decision fields'))
        for broken, reason in invalid:
            with self.subTest(broken=broken):
                self.write_json(path, broken)
                for argv in [('decisions', self.run, 'render'), ('prompts', self.iter)]:
                    with self.subTest(argv=argv):
                        self.call(*argv, code=1)
                        self.assertIn(mr.display_path(str(path)) + ': ' + reason, self.last_stderr)
                        self.assertEqual((self.iter / 'prompts.json').read_bytes(), prompts)
                        self.assertEqual((self.run / 'decisions.md').read_bytes(), markdown)
        for text, reason in [('', 'Expecting value'), ('{', 'Expecting property name'),
                             ('{"reviewId":1,"reviewId":2}', 'duplicate JSON key')]:
            with self.subTest(text=text):
                path.write_text(text)
                for argv in [('decisions', self.run, 'render'), ('prompts', self.iter)]:
                    with self.subTest(argv=argv):
                        self.call(*argv, code=1)
                        self.assertIn(mr.display_path(str(path)) + ': ' + reason, self.last_stderr)
                        self.assertEqual((self.iter / 'prompts.json').read_bytes(), prompts)
                        self.assertEqual((self.run / 'decisions.md').read_bytes(), markdown)
        self.write_json(path, value)
        run_path = self.run / 'run.json'
        run = self.read_json(run_path)
        for changes, reason in [({'decisionSequence': True}, 'invalid run state'),
                                ({'decisionSequence': -1}, 'invalid run state'),
                                ({'decisionSequence': 0}, 'invalid decision sequence'),
                                ({'decisionImports': []}, 'invalid run state'),
                                ({'decisionImports': {'receipt': 'D99'}}, 'import receipt without decision'),
                                ({'decisionImports': {'receipt': 1}}, 'invalid run state'),
                                ({'decisionImports': {'': 'D1'}}, 'invalid run state'),
                                ({'decisionImports': {'receipt': 'D0'}}, 'invalid run state'),
                                ({'decisionImports': {'receipt': 'X1'}}, 'invalid run state')]:
            with self.subTest(changes=changes):
                self.write_json(run_path, dict(run, **changes))
                self.call('decisions', self.run, 'render', code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual((self.run / 'decisions.md').read_bytes(), markdown)
        self.write_json(run_path, run)
        path.unlink()
        self.call('decisions', self.run, 'render', code=1)
        self.assertIn('import receipt without decision', self.last_stderr)

    def test_decisions_interrupted_save_restores_json_and_receipts(self):
        source = self.root / 'decision.json'
        self.write_json(source, self.decision())
        save = mr.save_json
        def interrupted_save(path, value):
            if path == self.run / 'run.json':
                raise KeyboardInterrupt
            return save(path, value)
        for exists in (False, True):
            if exists:
                self.add_decisions(self.decision())
            paths = [self.run / name for name in ('run.json', 'decisions.json', 'decisions.md')]
            saved = [p.read_bytes() if p.exists() else None for p in paths]
            self.write_json(source, self.decision(body='割り込み中の追加'))
            with patch.object(sys, 'argv', ['mr', 'decisions', str(self.run), 'add', '--input', str(source)]), \
                    patch.dict(os.environ, self.env), patch.object(mr, 'save_json', interrupted_save), \
                    patch.object(mr.signal, 'signal'), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(mr.main(), 1)
            self.assertIn('interrupted', stderr.getvalue())
            self.assertEqual([p.read_bytes() if p.exists() else None for p in paths], saved)

    def test_decisions_text_and_finding_statuses_are_preserved(self):
        for status in ('unresolved', 'fixed', 'on_hold', 'rejected'):
            fields = {'fixSummary': '修正', 'fixedIteration': 1} if status == 'fixed' else \
                     {'reason': '判断'} if status in ('on_hold', 'rejected') else {}
            self.add(status=status, **fields)
        item = self.decision(body='"引用" と `code`\n次の行', reason='理由\n続き',
                             findingIds=['F1', 'F2', 'F3', 'F4'])
        self.add_decisions(item)
        saved = self.read_json(self.run / 'decisions.json')['decisions'][0]
        self.assertEqual(saved['body'], item['body'])
        self.assertEqual(saved['reason'], item['reason'])
        text = (self.run / 'decisions.md').read_text()
        self.assertIn('D1（記録: iter-1、関連: F1, F2, F3, F4）', text)
        self.assertIn('"引用" と `code`\n  次の行', text)
        self.assertIn('理由: 理由\n  続き', text)
        self.assertEqual(self.add_decisions(dict(item, reason='別の理由'))['ids'], ['D2'])

    def test_decisions_triage_only_ja_and_no_japanese_target(self):
        self.repository()
        (self.repo / 'ja.txt').write_text('日本語\n')
        self.ja_initialize()
        self.add()
        self.add_decisions(self.decision(type='triage', findingIds=['F1']))
        for directory, included in [(self.iter, False), (self.run / 'iter-2', True)]:
            # 2 回目以降の ja-review は明示したときだけ起動する。
            options = ('--ja-review',) if included else ()
            jobs = [j for j in self.call('prompts', directory, *options)['reviewers'] if j['source'] == 'ja-review']
            self.assertEqual(len(jobs), 1)
            self.assertEqual('## 決定事項' in Path(jobs[0]['prompt']).read_text(), included)
        jobs = [j for j in self.call('prompts', self.run / 'iter-2', '--reconsider', 'F1', '--ja-review')['reviewers']
                if j['source'] == 'ja-review']
        self.assertEqual(len(jobs), 1)
        self.assertNotIn('## 決定事項', Path(jobs[0]['prompt']).read_text())
        (self.repo / 'ja.txt').write_text('english only\n')
        # 明示して起動しても、日本語の対象がなければ ja-review のジョブを作らない。
        jobs = self.call('prompts', self.run / 'iter-2', '--ja-review')['reviewers']
        self.assertFalse(any(j['source'] == 'ja-review' for j in jobs))

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env,
                              capture_output=True, check=True).stdout

    def repository(self, commit=True):
        self.git('init', '-b', 'main')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        (self.repo / 'a.txt').write_text('original\n')
        if commit:
            self.git('add', '.')
            self.git('commit', '-m', 'initial')
        marker = self.repo / '.fixture-init'
        marker.touch()
        self.initialize()
        marker.unlink()
        return self.iter

    def use_copy_mode(self, paths):
        run = self.read_json(self.run / 'run.json')
        run.update(git=False, mode='paths', paths=paths)
        self.write_json(self.run / 'run.json', run)

    def initialize(self, *options, code=0):
        (self.run / 'run.json').unlink()
        (self.run / 'findings.json').unlink()
        return self.call('init', self.run, '--cwd', self.repo, *options, code=code)

    def changed_repository(self, *options):
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        return self.initialize(*options)

    def ja_initialize(self, *options):
        return self.initialize('--ja-review', '--ja-skill', self.ja_skill(), '--roles', '', *options)

    def review_plan(self, jobs=None):
        plan = self.call('prompts', self.iter, '--roles', '')
        plan['reviewers'] = jobs or [self.job('claude', 'claude-general')]
        self.write_json(self.iter / 'prompts.json', plan)
        return self.iter

    def job(self, cli, source, timeout=2):
        prompt = self.iter / (source + '.prompt.md')
        prompt.parent.mkdir(exist_ok=True)
        prompt.write_text('review')
        return {'cli': cli, 'source': source, 'model': 'test', 'effort': 'medium',
                'prompt': str(prompt), 'output': str(prompt.parent / (source + '.md')),
                'timeout': timeout}

    def ready_diff(self):
        self.repository()
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fixed\n')
        self.call('fixdiff', self.iter)

    def verdict(self, **overrides):
        return dict({'verdict': 'needed', 'verdictId': 'v1', 'reason': 'new_risk',
                     'findings': [{'id': 'F1', 'resolved': True, 'rationale': 'resolved'}],
                     'newRisk': {'value': True, 'rationale': 'risk'},
                     'sections': [{'path': 'a.txt', 'newRiskProbability': .5,
                                   'newRiskRationale': 'section risk'}]}, **overrides)

    def fake_gate(self, value, code=0):
        self.fake('jev-guard', 'import sys\nprint(' + repr(json.dumps(value)) + ')\nsys.exit(' + str(code) + ')\n')

    def test_gate_min_confidence_argument_and_verdicts(self):
        self.ready_diff()
        for changes, eligible in [
                ({'verdict': 'skippable', 'reviewPrompt': 'confirm'}, False),
                ({'reason': 'low_confidence',
                  'findings': [{'id': 'F1', 'resolved': True, 'confidence': .1,
                                'probability': .56, 'rationale': 'uncertain fix'}],
                  'newRisk': {'value': False, 'confidence': 1, 'probability': 0},
                  'rechecks': [{'findingIds': ['F1'], 'paths': ['a.txt'], 'mode': 'full'},
                               {'findingIds': ['F2'], 'paths': ['b.txt'], 'mode': 'full'}],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F1']}]}, True),
                ({'reason': 'oversized', 'oversized': True}, False)]:
            with self.subTest(changes=changes):
                (self.root / 'gate-argv.json').unlink(missing_ok=True)
                value = self.verdict(**changes)
                self.fake('jev-guard', "import json,sys\nfrom pathlib import Path\n"
                          + 'Path(' + repr(str(self.root / 'gate-argv.json')) + ').write_text(json.dumps(sys.argv))\n'
                          + 'print(' + repr(json.dumps(value)) + ')\n')
                result = self.call('gate', self.iter)
                argv = self.read_json(self.root / 'gate-argv.json')
                self.assertIn('--min-confidence', argv)
                self.assertEqual(argv[argv.index('--min-confidence') + 1], '0.2')
                self.assertEqual(result['status'], 'evaluated')
                self.assertEqual(result['next'], 'caller_decision')
                self.assertEqual(result['verdict'], value)
                self.assertEqual(result['overruleEligible'], eligible)
                if changes.get('reason') == 'low_confidence':
                    self.assertEqual(result['grounds'], [{'kind': 'finding', 'id': 'F1',
                        'confidence': .12, 'rationale': 'uncertain fix',
                        'rechecks': [{'findingIds': ['F1'], 'paths': ['a.txt'], 'mode': 'full'}]}])
                    self.assertEqual(self.stats_rows()[-1]['gate']['verdictReason'], 'low_confidence')

    def test_gate_low_confidence_boundaries_and_missing_evidence(self):
        self.ready_diff()
        for confidence, probability, expected in [(.19, .595, .19), (.2, .599, .198),
                (.2, .6, None), (.21, .605, None), (0, .5, 0), (.1, .7, None),
                (None, None, None), (.1, None, .1), (.2, None, None)]:
            with self.subTest(confidence=confidence, probability=probability):
                finding = {'id': 'F1', 'resolved': True, 'confidence': confidence,
                           'probability': probability, 'rationale': 'uncertain'}
                self.fake_gate(self.verdict(reason='low_confidence', findings=[finding],
                    newRisk={'value': False, 'confidence': 1, 'probability': 0}, sections=[{'path': 'a.txt', 'ownedFindingIds': ['F1']}]))
                result = self.call('gate', self.iter)
                self.assertEqual(result['status'], 'evaluated')
                self.assertEqual(result['grounds'], [] if expected is None else [
                    {'kind': 'finding', 'id': 'F1', 'confidence': expected,
                     'rationale': 'uncertain', 'rechecks': []}])
                self.assertEqual(result['overruleEligible'], expected is not None)
        for changes, grounds in [
                ({'findings': []}, []),
                ({'findings': [{'id': 'F1', 'resolved': True}]}, []),
                ({'findings': [{'id': 'F1', 'resolved': False}]},
                 [{'kind': 'finding', 'id': 'F1', 'rationale': None, 'rechecks': []}]),
                ({'findings': [{'id': 'F1', 'resolved': None, 'confidence': .1}]},
                 [{'kind': 'finding', 'id': 'F1', 'confidence': .1, 'rationale': None, 'rechecks': []}]),
                ({'findings': [{'id': 'F1', 'resolved': True, 'confidence': .1}],
                  'sections': [{'path': 'a.txt', 'error': 'failed'}]},
                 [{'kind': 'finding', 'id': 'F1', 'confidence': .1, 'rationale': None, 'rechecks': []}])]:
            with self.subTest(changes=changes):
                value = self.verdict(reason='low_confidence', newRisk={'value': False}, sections=[])
                value.update(changes)
                self.fake_gate(value)
                result = self.call('gate', self.iter)
                self.assertFalse(result['overruleEligible'])
                self.assertEqual(result['grounds'], grounds)

    def test_gate_low_confidence_findings_in_multiple_sections(self):
        self.ready_diff()
        for reason, first_ids, second_ids, eligible in [
                ('low_confidence', ['F1'], ['F1'], False),
                ('low_confidence', ['F1'], ['F2'], True),
                ('fix_not_resolved', ['F1'], ['F1'], True),
                ('low_confidence', ['F1', 'F1'], ['F2'], True),
                ('low_confidence', ['F1'], [], True),
                ('low_confidence', ['F1'], None, True)]:
            with self.subTest(reason=reason, first_ids=first_ids, second_ids=second_ids):
                sections = [{'path': 'a.txt', 'findingIds': first_ids}, {'path': 'b.txt'}]
                if second_ids is not None:
                    sections[1]['findingIds'] = second_ids
                self.fake_gate(self.verdict(reason=reason,
                    findings=[{'id': 'F1', 'resolved': reason != 'fix_not_resolved'},
                              {'id': 'F2', 'resolved': True, 'confidence': .1}],
                    newRisk={'value': False}, sections=sections))
                result = self.call('gate', self.iter)
                self.assertEqual(result['overruleEligible'], eligible)
                self.assertEqual(result['grounds'], [
                    {'kind': 'finding', 'id': 'F2', 'confidence': .1, 'rationale': None, 'rechecks': []}]
                    if reason == 'low_confidence' else [
                    {'kind': 'finding', 'id': 'F1', 'rationale': None, 'rechecks': []}])

    def test_gate_low_confidence_owned_finding_ids(self):
        self.ready_diff()
        for sections, eligible in [
                # 担当区画が分かれば、findingIds に重複があっても覆せる。
                ([{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': ['F1']},
                  {'path': 'b.txt', 'findingIds': ['F1', 'F2'], 'ownedFindingIds': ['F2']}], True),
                ([{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': ['F1']},
                  {'path': 'b.txt', 'findingIds': ['F1', 'F2'], 'ownedFindingIds': ['F1', 'F2']}], False),
                # findings[] にない ID の重複は検査しない。
                ([{'path': 'a.txt', 'findingIds': ['F1', 'F3'], 'ownedFindingIds': ['F1', 'F3']},
                  {'path': 'b.txt', 'findingIds': ['F2', 'F3'], 'ownedFindingIds': ['F2', 'F3']}], True),
                ([{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': ['F1']},
                  {'path': 'b.txt', 'findingIds': ['F1']}], False),
                # 持たない区画が混ざっても、findingIds に重複がなければ覆せる。
                ([{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': ['F1']},
                  {'path': 'b.txt', 'findingIds': ['F2']}], True),
                # 担当区画のない指摘は、解消を尋ねた区画が分からず確かめられない。
                ([{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': []},
                  {'path': 'b.txt', 'findingIds': ['F1'], 'ownedFindingIds': []}], False),
                ([{'path': 'a.txt', 'findingIds': ['F1', 'F2'], 'ownedFindingIds': ['F1']},
                  {'path': 'b.txt', 'findingIds': ['F2'], 'ownedFindingIds': []}], False),
                ([{'path': 'a.txt', 'findingIds': ['F1', 'F2'], 'ownedFindingIds': ['F1', 'F1', 'F2']}], True)]:
            with self.subTest(sections=sections):
                self.fake_gate(self.verdict(reason='low_confidence',
                    findings=[{'id': 'F1', 'resolved': True}, {'id': 'F2', 'resolved': True, 'confidence': .1}],
                    newRisk={'value': False}, sections=sections))
                result = self.call('gate', self.iter)
                self.assertEqual(result['status'], 'evaluated')
                self.assertEqual(result['overruleEligible'], eligible)
                self.assertEqual(result['grounds'], [
                    {'kind': 'finding', 'id': 'F2', 'confidence': .1, 'rationale': None, 'rechecks': []}])
        # 確信度不足の根拠がなければ、担当区画が分かっていても覆せない。
        self.fake_gate(self.verdict(reason='low_confidence', findings=[{'id': 'F1', 'resolved': True}],
            newRisk={'value': False}, sections=[{'path': 'a.txt', 'findingIds': ['F1'], 'ownedFindingIds': ['F1']}]))
        result = self.call('gate', self.iter)
        self.assertFalse(result['overruleEligible'])
        self.assertEqual(result['grounds'], [])

    def test_gate_unmatched_findings_grounds(self):
        self.ready_diff()
        resolved = [{'id': 'F1', 'resolved': True}, {'id': 'F3', 'resolved': True}]
        uncertain = [{'id': 'F1', 'resolved': True}, {'id': 'F2', 'resolved': True, 'confidence': .1}]
        f2_ground = {'kind': 'finding', 'id': 'F2', 'confidence': .1, 'rationale': None, 'rechecks': []}
        for changes, grounds, eligible in [
                # jev-guard は対応する区画のない指摘を判定せず resolved: null で返す。未対応の反証対象として覆せる。
                ({'reason': 'fix_not_resolved', 'findings': [{'id': 'F1', 'resolved': None},
                  {'id': 'F2', 'resolved': True}, {'id': 'F3', 'resolved': None}],
                  'newRisk': {'value': False}, 'unmatchedFindings': ['F1', 'F3'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F2']}]},
                 [{'kind': 'unmatched', 'id': 'F1', 'rationale': None},
                  {'kind': 'unmatched', 'id': 'F3', 'rationale': None}], True),
                # 未対応に載らない指摘が未判定なら覆せない。
                ({'reason': 'fix_not_resolved', 'findings': [{'id': 'F1', 'resolved': None},
                  {'id': 'F2', 'resolved': True}, {'id': 'F3', 'resolved': None}],
                  'newRisk': {'value': False}, 'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F2']}]},
                 [{'kind': 'unmatched', 'id': 'F1', 'rationale': None}], False),
                # 一部の位置だけ区画に対応した未対応の指摘は、担当区画で判定される。
                ({'reason': 'fix_not_resolved',
                  'findings': [{'id': 'F1', 'resolved': True}, {'id': 'F2', 'resolved': False, 'rationale': 'not fixed'}],
                  'newRisk': {'value': True, 'rationale': 'risk'}, 'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F1', 'F2']}]},
                 [{'kind': 'finding', 'id': 'F2', 'rationale': 'not fixed', 'rechecks': []},
                  {'kind': 'unmatched', 'id': 'F1', 'rationale': None}, {'kind': 'newRisk', 'rationale': 'risk'}], True),
                # 区画がない出力で判定済みの指摘があれば、担当区画を確かめられない。
                ({'reason': 'fix_not_resolved', 'findings': resolved, 'newRisk': {'value': False},
                  'unmatchedFindings': ['F1', 'F3']},
                 [{'kind': 'unmatched', 'id': 'F1', 'rationale': None},
                  {'kind': 'unmatched', 'id': 'F3', 'rationale': None}], False),
                # 未解消かつ未対応の指摘は、両方の根拠になる。
                ({'reason': 'fix_not_resolved', 'findings': [{'id': 'F1', 'resolved': False}],
                  'newRisk': {'value': False}, 'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F1']}]},
                 [{'kind': 'finding', 'id': 'F1', 'rationale': None, 'rechecks': []},
                  {'kind': 'unmatched', 'id': 'F1', 'rationale': None}], True),
                # 判定理由に対応する根拠（指摘・未対応）がなく、新リスクの根拠だけでは覆せない。
                ({'reason': 'fix_not_resolved', 'findings': resolved,
                  'newRisk': {'value': True, 'rationale': 'risk'}},
                 [{'kind': 'newRisk', 'rationale': 'risk'}], False),
                # 未対応が空なら確信度の検査は広げない。
                ({'reason': 'fix_not_resolved', 'findings': uncertain, 'newRisk': {'value': False},
                  'unmatchedFindings': []}, [], False),
                # 未対応がある fix_not_resolved では、newRisk と区画の確率からも確信度不足の根拠を出す。
                ({'reason': 'fix_not_resolved', 'findings': [{'id': 'F1', 'resolved': None}, {'id': 'F2', 'resolved': True}],
                  'newRisk': {'value': False, 'probability': .45}, 'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F2'], 'newRiskProbability': .45}]},
                 [{'kind': 'unmatched', 'id': 'F1', 'rationale': None},
                  {'kind': 'newRisk', 'confidence': .1, 'rationale': None},
                  {'kind': 'section', 'path': 'a.txt', 'confidence': .1, 'rationale': None}], True),
                # needed の理由を特定できない fix_not_resolved は覆せない。
                ({'reason': 'fix_not_resolved', 'findings': resolved, 'newRisk': {'value': False},
                  'unmatchedFindings': []}, [], False),
                ({'reason': 'fix_not_resolved', 'findings': resolved, 'newRisk': {'value': False}}, [], False),
                # 未対応があると jev-guard は確信度不足より先に fix_not_resolved を返すので、
                # 確信度の根拠と担当区画の検査を同じく適用する。
                ({'reason': 'fix_not_resolved', 'findings': uncertain, 'newRisk': {'value': False},
                  'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F1']}, {'path': 'b.txt', 'ownedFindingIds': ['F2']}]},
                 [f2_ground, {'kind': 'unmatched', 'id': 'F1', 'rationale': None}], True),
                ({'reason': 'fix_not_resolved', 'findings': uncertain, 'newRisk': {'value': False},
                  'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'ownedFindingIds': ['F1', 'F2']}, {'path': 'b.txt', 'ownedFindingIds': ['F2']}]},
                 [f2_ground, {'kind': 'unmatched', 'id': 'F1', 'rationale': None}], False),
                ({'reason': 'fix_not_resolved', 'findings': uncertain, 'newRisk': {'value': False},
                  'unmatchedFindings': ['F1'],
                  'sections': [{'path': 'a.txt', 'findingIds': ['F1', 'F2']}, {'path': 'b.txt', 'findingIds': ['F2']}]},
                 [f2_ground, {'kind': 'unmatched', 'id': 'F1', 'rationale': None}], False),
                ({'verdict': 'skippable', 'reviewPrompt': 'confirm', 'findings': resolved,
                  'newRisk': {'value': False}}, [], False)]:
            with self.subTest(changes=changes):
                self.fake_gate(self.verdict(**dict({'sections': []}, **changes)))
                result = self.call('gate', self.iter)
                self.assertEqual(result['status'], 'evaluated')
                self.assertEqual(result['grounds'], grounds)
                self.assertEqual(result['overruleEligible'], eligible)

    def test_gate_low_confidence_risk_and_section_grounds(self):
        self.ready_diff()
        self.fake_gate(self.verdict(reason='low_confidence',
            findings=[{'id': 'F1', 'resolved': False, 'confidence': .1, 'rationale': 'fix'}],
            newRisk={'value': False, 'confidence': .2, 'probability': .401, 'rationale': 'risk'},
            sections=[{'path': 'a.txt', 'newRiskProbability': .401, 'newRiskRationale': 'section'},
                      {'path': 'b.txt', 'confidence': .1, 'newRiskProbability': .4},
                      {'path': 'c.txt', 'newRiskProbability': .6},
                      {'path': 'd.txt', 'newRiskProbability': .5},
                      {'path': 'e.txt', 'confidence': .1, 'newRiskProbability': .9},
                      {'path': 'f.txt', 'confidence': .1}]))
        result = self.call('gate', self.iter)
        self.assertTrue(result['overruleEligible'])
        self.assertEqual(result['grounds'], [
            {'kind': 'finding', 'id': 'F1', 'confidence': .1, 'rationale': 'fix', 'rechecks': []},
            {'kind': 'newRisk', 'confidence': .198, 'rationale': 'risk'},
            {'kind': 'section', 'path': 'a.txt', 'confidence': .198, 'rationale': 'section'},
            {'kind': 'section', 'path': 'c.txt', 'rationale': None},
            {'kind': 'section', 'path': 'd.txt', 'confidence': 0, 'rationale': None},
            {'kind': 'section', 'path': 'e.txt', 'rationale': None}])
        self.fake_gate(self.verdict(reason='low_confidence', newRisk={'value': False, 'confidence': .1},
                                    sections=[{'path': 'a.txt', 'ownedFindingIds': ['F1']}]))
        result = self.call('gate', self.iter)
        self.assertTrue(result['overruleEligible'])
        self.assertEqual(result['grounds'], [{'kind': 'newRisk', 'confidence': .1, 'rationale': None}])
        self.fake_gate(self.verdict(reason='low_confidence', findings=[],
                                    newRisk={'value': None, 'probability': .45}, sections=[]))
        result = self.call('gate', self.iter)
        self.assertTrue(result['overruleEligible'])
        self.assertEqual(result['grounds'], [{'kind': 'newRisk', 'confidence': .1, 'rationale': None}])
        for reason in ('new_risk', 'fix_not_resolved'):
            with self.subTest(reason=reason):
                self.fake_gate(self.verdict(reason=reason,
                    findings=[{'id': 'F1', 'resolved': True, 'confidence': .1}],
                    newRisk={'value': False, 'probability': .45}, sections=[]))
                result = self.call('gate', self.iter)
                self.assertEqual(result['grounds'], [])
                # 判定理由に対応する根拠がなければ、needed の理由を特定できないので覆せない。
                self.assertFalse(result['overruleEligible'])
        for findings, sections, grounds, eligible in [
                # new_risk の根拠にならない指摘の根拠だけでは覆せない。
                ([{'id': 'F1', 'resolved': False}], [],
                 [{'kind': 'finding', 'id': 'F1', 'rationale': None, 'rechecks': []}], False),
                # しきい値ちょうどの区画の根拠だけでも覆せる。
                ([{'id': 'F1', 'resolved': True}], [{'path': 'a.txt', 'newRiskProbability': .5}],
                 [{'kind': 'section', 'path': 'a.txt', 'rationale': None}], True)]:
            with self.subTest(findings=findings, sections=sections):
                self.fake_gate(self.verdict(reason='new_risk', findings=findings, newRisk={'value': False},
                                            sections=sections))
                result = self.call('gate', self.iter)
                self.assertEqual(result['grounds'], grounds)
                self.assertEqual(result['overruleEligible'], eligible)

    def ja_skill(self):
        skill = self.root / 'ja-skill'
        (skill / 'references').mkdir(parents=True)
        (skill / 'SKILL.md').write_text('ja skill')
        (skill / 'references/prompt.md').write_text('校閲して\n')
        self.fake_agy()
        return skill

    def collection_fixture(self, text, patch=None, *, ja_review=False):
        directory = self.run / 'iter-2'
        self.call('prompts', directory, '--roles', '', *(['--ja-review'] if ja_review else []))
        self.fake('claude', 'print(' + repr(text) + ')')
        self.call('review', directory)
        if patch is not None:
            previous = self.run / 'iter-1'
            (previous / 'fix.diff').write_text(patch)
            (previous / 'snapshot.mode').write_text('copy')
            self.write_json(previous / 'fixdiff.json', {'mode': 'copy', 'empty': not patch,
                'diffHash': mr.digest(patch.encode()), 'state': {'files': {}, 'diffHash': mr.digest(patch.encode())},
                'afterCheck': False, 'changed': False})
        return self.call('collect', directory)

    def report(self, line, problem='不備', path='a.py'):
        return f'### 指摘1（重要度: 低）\n- ファイル: {path}:{line}\n- 問題: {problem}\n- 修正案: 直す\n'

    def test_fake_replaces_links_and_files_without_writing_link_targets(self):
        target = self.root / 'real-cli'
        target.write_bytes(b'original executable\n')
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                destination = self.root / ('missing-cli' if dangling else 'real-cli')
                cli = self.bin / 'replacement'
                cli.unlink(missing_ok=True)
                cli.symlink_to(destination)
                self.fake('replacement', "print('first')\n")
                self.assertFalse(cli.is_symlink())
                self.fake('replacement', "print('second')\n")
                self.assertIn("print('second')", cli.read_text(encoding='utf-8'))
                self.assertEqual(target.read_bytes(), b'original executable\n')
                if dangling:
                    self.assertFalse(destination.exists())

    def test_add_and_fix_preserve_schema_and_iteration(self):
        self.fake_render_guard()
        result = self.add()
        self.assertEqual(result['ids'], ['F1'])
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', '1', '--summary', '検証を追加')
        finding = self.read_json(self.run / 'findings.json')['findings'][0]
        self.assertEqual(finding['status'], 'fixed')
        self.assertEqual(finding['fixedIteration'], 1)
        self.assertEqual(finding['fixSummary'], '検証を追加')
        self.assertNotIn('reason', finding)

    def test_add_line_unknown_and_repeated_input(self):
        self.fake_render_guard()
        self.add(line=None)
        self.add(line=None)
        items = self.read_json(self.run / 'findings.json')['findings']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['line'], 1)
        self.assertEqual(items[0]['problem'], '［行なし］不備')

    def test_snapshot_includes_existing_changes_and_is_immutable(self):
        self.repository()
        (self.repo / 'a.txt').write_text('before delegation\n')
        (self.repo / '未追跡.txt').write_text('untracked\n')
        index = self.git('ls-files', '--stage')
        result = self.call('snapshot', self.iter)
        self.assertEqual(result['mode'], 'tree')
        tree = (self.iter / 'snapshot.tree').read_bytes()
        self.assertEqual(self.git('cat-file', '-p', tree.decode().strip() + ':未追跡.txt'), b'untracked\n')
        (self.repo / 'a.txt').write_text('after delegation\n')
        self.call('snapshot', self.iter, code=1)
        self.assertEqual(self.last_stderr.strip(), 'snapshot already saved')
        self.assertEqual((self.iter / 'snapshot.tree').read_bytes(), tree)
        self.assertEqual(self.git('ls-files', '--stage'), index)

    def test_snapshot_without_head(self):
        self.repository(commit=False)
        self.call('snapshot', self.iter)
        tree = (self.iter / 'snapshot.tree').read_text(encoding='utf-8').strip()
        self.assertEqual(self.git('cat-file', '-p', tree + ':a.txt'), b'original\n')

    def test_copy_snapshot_limits_files(self):
        (self.repo / 'a.txt').write_text('a\n')
        (self.repo / 'outside.txt').write_text('outside\n')
        self.initialize('--path', 'a.txt')
        self.call('snapshot', self.iter)
        self.assertEqual((self.iter / 'snapshot.mode').read_text(encoding='utf-8').strip(), 'copy')
        self.assertEqual((self.iter / 'snapshot.files').read_bytes(), b'a.txt\0')
        self.assertFalse((self.iter / 'snapshot/outside.txt').exists())

    def test_fixdiff_excludes_original_review_changes_and_checks_once(self):
        self.repository()
        (self.repo / 'a.txt').write_text('review change\n')
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fix\n')
        result = self.call('fixdiff', self.iter)
        self.assertFalse(result['empty'])
        patch = (self.iter / 'fix.diff').read_text(encoding='utf-8')
        self.assertIn('-review change', patch)
        self.assertNotIn('-original', patch)
        before = (self.iter / 'snapshot.tree').read_bytes()
        (self.repo / 'a.txt').write_text('formatter\n')
        result = self.call('fixdiff', self.iter, '--after-check')
        self.assertTrue(result['changed'])
        self.assertIn('+formatter', (self.iter / 'fix.diff').read_text(encoding='utf-8'))
        self.assertEqual((self.iter / 'snapshot.tree').read_bytes(), before)
        self.call('fixdiff', self.iter, '--after-check', code=1)
        self.assertIn('after-check already completed', self.last_stderr)

    def test_empty_tree_diff_and_invalid_mode(self):
        self.repository()
        self.call('snapshot', self.iter)
        self.assertTrue(self.call('fixdiff', self.iter)['empty'])
        (self.iter / 'snapshot.mode').write_text('invalid')
        self.call('fixdiff', self.iter, code=1)
        self.assertIn('invalid snapshot.mode', self.last_stderr)
        self.assertFalse((self.iter / 'fixdiff.json').exists())

    def test_copy_empty_deletion_detected_after_check(self):
        self.repository()
        (self.repo / 'empty').touch()
        self.use_copy_mode(['empty'])
        self.call('snapshot', self.iter)
        self.call('fixdiff', self.iter)
        (self.repo / 'empty').unlink()
        result = self.call('fixdiff', self.iter, '--after-check')
        self.assertTrue(result['empty'])
        self.assertTrue(result['changed'])

    def test_init_uncommitted_and_prompts_read_canonical_text(self):
        self.changed_repository('--roles', 'test-quality', '--exclude', 'ja-review')
        self.call('prompts', self.iter)
        plan = self.read_json(self.iter / 'prompts.json')
        self.assertEqual(len(plan['reviewers']), 3)
        general = (self.iter / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertEqual(general, (self.iter / 'role-general.prompt.md').read_text(encoding='utf-8'))
        self.assertIn('+change', general)
        self.assertIn('### 指摘N（重要度: 高/中/低）', general)
        self.assertIn('あなたはテスト品質', (self.iter / 'role-test-quality.prompt.md').read_text(encoding='utf-8'))

    def test_init_no_git_requires_explicit_target(self):
        self.initialize(code=1)
        self.assertEqual(self.last_stderr.strip(), 'non-git target requires --path')

    def test_init_large_diff_preserved(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n' * 40000)
        self.initialize('--diff-budget', '10')
        self.call('prompts', self.iter)
        prompt = (self.iter / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn(str(self.iter / 'target.diff'), prompt)
        self.assertGreater((self.iter / 'target.diff').stat().st_size, mr.DIFF_BUDGET)
        self.assertEqual((self.iter / 'target.diff').read_text(encoding='utf-8').splitlines().count('+日本語'), 40000)

    def test_codex_profile_exclusion_and_no_ja_skill(self):
        self.repository()
        self.ja_skill()
        (self.repo / 'a.txt').write_text('日本語\n')
        self.initialize('--profile', 'codex', '--roles', 'bug-hunt', '--exclude', 'claude',
                        '--ja-review', '--ja-skill', str(self.root / 'missing'))
        self.call('prompts', self.iter)
        items = self.read_json(self.iter / 'prompts.json')['reviewers']
        self.assertEqual([i['source'] for i in items], ['codex-general', 'agy-general', 'codex-bug-hunt'])
        self.assertEqual([i['effort'] for i in items], ['medium', None, 'high'])
        run = self.read_json(self.run / 'run.json')
        run['jaSkill'] = str(self.root / 'ja-skill')
        self.write_json(self.run / 'run.json', run)
        (self.bin / 'agy').unlink()
        self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))

    def test_review_retry_and_collect_multiple_locations(self):
        self.review_plan()
        self.fake('claude', """from pathlib import Path
p=Path('count'); n=int(p.read_text(encoding='utf-8'))+1 if p.exists() else 1; p.write_text(str(n))
print('挨拶' if n==1 else '### 指摘1（重要度: 低）\\n- ファイル: 日本語.py:3（他: 日本語.py:9）\\n- 問題: 不備\\n- 修正案: 修正')
""")
        result = self.call('review', self.iter)
        self.assertEqual(len(result['reviewers'][0]['attempts']), 2)
        collected = self.call('collect', self.iter)
        self.assertEqual(len(collected['findings']), 1)
        self.assertIsNone(collected['findings'][0]['nearPreviousFix'])
        self.assertEqual(len(collected['findings'][0]['locations']), 2)

    def test_review_timeout_and_missing_are_absent(self):
        self.review_plan([self.job('claude', 'claude-general', .05), self.job('not-installed', 'missing')])
        self.fake('claude', "import os,time\nfrom pathlib import Path\nPath('started-'+str(os.getpid())).touch()\ntime.sleep(60)\n")
        self.review_after_start()
        result = self.read_json(self.iter / 'review.json')
        self.assertTrue(all(i['status'] == 'absent' for i in result['reviewers']))
        self.assertEqual(len(result['reviewers'][0]['attempts']), 2)
        self.assertEqual(result['reviewers'][1]['reason'], 'not installed')
        self.assertEqual(result['reviewers'][1]['attempts'], [])
        self.call('collect', self.iter, code=1)
        self.assertIn('no successful reviews', self.last_stderr)

    USAGE_LIMIT_ERROR = ('ERROR: You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage '
                         'to purchase more credits or try again at Jan 6th, 2027 10:39 AM.')

    def fake_codex_failure(self, *stderrs, code=1, report=None):
        # 試行ごとに stderr を変える。実物と同じくプロンプトの写しを先に出す。最後の値は以降の試行でも使う。
        self.fake('codex', f"""import sys
from pathlib import Path
output = Path(sys.argv[sys.argv.index('-o') + 1])
stderrs = {stderrs!r}
number = int(output.stem.rsplit('-', 1)[1])
sys.stderr.write('user\\n' + sys.stdin.read() + '\\n' + stderrs[min(number, len(stderrs)) - 1])
if {report!r} is not None:
    output.write_text({report!r})
sys.exit({code})
""")

    def fake_claude_recorder(self, body="print('問題なし')"):
        # 引数と標準入力を、並列でも混ざらないようプロセスごとのファイルに記録する。
        calls = self.root / 'claude-calls'
        shutil.rmtree(calls, ignore_errors=True)
        calls.mkdir()
        self.fake('claude', f"""import json, os, sys
from pathlib import Path
text = sys.stdin.read()
Path({str(calls)!r}, str(os.getpid())).write_text(json.dumps([sys.argv[1:], text]))
{body}
""")
        return calls

    def limited_review(self, *options, confirm=False, code=0):
        (self.repo / 'a.txt').write_text('change\n')
        self.initialize('--path', 'a.txt', '--roles', '', *options)
        self.call('prompts', self.iter, *(['--confirm'] if confirm else []))
        self.call('review', self.iter, code=code)
        review = self.read_json(self.iter / 'review.json')
        return review, {job['source']: job for job in review['reviewers']}

    def test_codex_usage_limit_runs_claude_substitute(self):
        for error in (self.USAGE_LIMIT_ERROR + '\n', self.USAGE_LIMIT_ERROR.replace('’', "'") + '\n\n'):
            with self.subTest(error=error):
                self.fake_codex_failure(error)
                calls = self.fake_claude_recorder()
                review, jobs = self.limited_review()
                self.assertEqual(list(jobs), ['claude-general', 'codex-general', 'claude-for-codex-general'])
                codex, substitute = jobs['codex-general'], jobs['claude-for-codex-general']
                self.assertEqual((codex['status'], codex['reason'], len(codex['attempts'])),
                                 ('absent', 'usage limit', 1))
                self.assertEqual((substitute['status'], substitute['cli'], substitute['model'], substitute['effort'],
                                  substitute['substituteFor'], substitute['prompt']),
                                 ('success', 'claude', 'claude-opus-5-6', 'medium', 'codex-general', codex['prompt']))
                self.assertEqual(review['absent'], ['codex-general'])
                self.assertEqual(review['substitutes'], {'codex-general': 'claude-for-codex-general'})
                self.assertFalse(Path(codex['output']).exists())
                prompt = Path(codex['prompt']).read_text()
                recorded = [json.loads(path.read_text()) for path in calls.iterdir()]
                self.assertEqual(len(recorded), 2)
                self.assertIn([['-p', '--model', 'claude-opus-5-6', '--effort', 'medium',
                                '--tools', 'Read,Glob,Grep'], prompt], recorded)

    def test_codex_other_failures_have_no_substitute(self):
        limit = self.USAGE_LIMIT_ERROR + '\n'
        for name, stderr, options, status, reason, attempts in [
                ('network', 'ERROR: stream disconnected\n', {}, 'absent', 'exit 1', 2),
                ('quoted limit', limit + 'ERROR: stream disconnected\n', {}, 'absent', 'exit 1', 2),
                ('indented limit', None, {'stderr': '  ' + limit}, 'absent', 'exit 1', 2),
                ('limit inside line', 'warning: ' + limit, {}, 'absent', 'exit 1', 2),
                ('blank stderr', None, {'stderr': '\n \n'}, 'absent', 'exit 1', 2),
                ('invalid report', limit, {'code': 0, 'report': '挨拶'}, 'absent', 'no valid report', 2),
                ('successful exit', limit, {'code': 0, 'report': '問題なし'}, 'success', None, 1)]:
            with self.subTest(name=name):
                if stderr is None:
                    # プロンプトの写しを出さず、stderr 全体をこの値だけにする。
                    self.fake('codex', f"import sys\nsys.stderr.write({options['stderr']!r})\nsys.exit(1)\n")
                else:
                    self.fake_codex_failure(stderr, **options)
                review, jobs = self.limited_review()
                self.assertEqual(list(jobs), ['claude-general', 'codex-general'])
                job = jobs['codex-general']
                self.assertEqual((job['status'], job.get('reason'), len(job['attempts'])), (status, reason, attempts))
                self.assertEqual(review['substitutes'], {})

        self.fake('codex', 'import sys, time\nprint(' + repr(self.USAGE_LIMIT_ERROR)
                  + ', file=sys.stderr, flush=True)\ntime.sleep(60)\n')
        (self.repo / 'a.txt').write_text('change\n')
        self.initialize('--path', 'a.txt', '--roles', '')
        plan = self.call('prompts', self.iter)
        next(job for job in plan['reviewers'] if job['cli'] == 'codex')['timeout'] = 2
        self.write_json(self.iter / 'prompts.json', plan)
        review = self.call('review', self.iter)
        self.assertEqual([(job['source'], job.get('reason')) for job in review['reviewers']],
                         [('claude-general', None), ('codex-general', 'timeout')])
        # 実際に枠切れの文言が出たうえでの時間切れだと確かめる。
        self.assertIn('usage limit', review['reviewers'][1]['attempts'][0]['stderrTail'])

        (self.bin / 'codex').unlink()
        review, jobs = self.limited_review()
        self.assertEqual(jobs['codex-general']['reason'], 'not installed')
        self.assertEqual(review['substitutes'], {})

    def test_codex_usage_limit_on_retry_and_substitute_failures(self):
        self.fake_codex_failure('ERROR: stream disconnected\n', self.USAGE_LIMIT_ERROR + '\n')
        self.fake_claude_recorder(f"""marker = Path({str(self.root)!r}, 'substitute-count')
with marker.open('a') as stream:
    stream.write('x')
print('挨拶' if marker.stat().st_size == 1 else '問題なし')""")
        # claude の総合と呼び出し回数が混ざらないよう、ジョブを codex だけに絞る。
        (self.repo / 'a.txt').write_text('change\n')
        self.initialize('--path', 'a.txt', '--roles', '')
        plan = self.call('prompts', self.iter)
        codex_only = dict(plan, reviewers=[job for job in plan['reviewers'] if job['cli'] == 'codex'])
        self.write_json(self.iter / 'prompts.json', codex_only)
        codex, substitute = self.call('review', self.iter)['reviewers']
        self.assertEqual((codex['reason'], len(codex['attempts'])), ('usage limit', 2))
        self.assertEqual((substitute['status'], len(substitute['attempts'])), ('success', 2))

        self.fake('claude', 'raise SystemExit(3)')
        self.call('review', self.iter, code=1)
        self.assertIn('all reviewers failed', self.last_stderr)
        review = self.read_json(self.iter / 'review.json')
        self.assertEqual(review['absent'], ['claude-for-codex-general', 'codex-general'])
        self.assertEqual(review['substitutes'], {'codex-general': 'claude-for-codex-general'})
        self.assertEqual([(job['reason'], len(job['attempts'])) for job in review['reviewers']],
                         [('usage limit', 2), ('exit 3', 2)])

        # ほかのレビュアーが成功していれば、代役が失敗しても続行する。
        self.fake_agy()
        self.fake('claude', 'raise SystemExit(3)')
        review, _ = self.limited_review()
        self.assertEqual(review['absent'], ['claude-for-codex-general', 'claude-general', 'codex-general'])
        self.assertTrue(review['success'])

        (self.bin / 'claude').unlink()
        _, jobs = self.limited_review()
        self.assertEqual((jobs['claude-for-codex-general']['reason'], jobs['claude-for-codex-general']['attempts']),
                         ('not installed', []))

    def test_codex_usage_limit_respects_selection_profile_and_confirm(self):
        self.fake_codex_failure(self.USAGE_LIMIT_ERROR + '\n')
        for options, confirm, code, expected in [
                (('--exclude', 'codex'), False, 0, ['claude-general']),
                (('--only', 'codex'), False, 1, ['codex-general']),
                (('--exclude', 'claude'), False, 1, ['codex-general']),
                (('--profile', 'codex', '--roles', 'bug-hunt'), False, 0,
                 ['claude-general', 'codex-general', 'claude-for-codex-general',
                  'codex-bug-hunt', 'claude-for-codex-bug-hunt']),
                ((), True, 0, ['claude-general', 'codex-general', 'claude-for-codex-general',
                               'claude-bug-hunt', 'claude-test-quality'])]:
            with self.subTest(options=options, confirm=confirm):
                _, jobs = self.limited_review(*options, confirm=confirm, code=code)
                self.assertEqual(list(jobs), expected)
                for source, job in jobs.items():
                    if source.startswith('claude-for-'):
                        self.assertEqual((job['model'], job['effort']), ('claude-opus-5-6', 'medium'))
                        self.assertEqual(job['prompt'], jobs[job['substituteFor']]['prompt'])
                self.assertEqual(self.read_json(self.run / 'run.json')['confirmIterations'], [1] if confirm else [])

    def test_codex_substitute_findings_stats_and_recovery(self):
        self.fake_codex_failure(self.USAGE_LIMIT_ERROR + '\n')
        self.fake('claude', 'print(' + repr(self.report(1)) + ')')
        _, jobs = self.limited_review()
        substitute_output = Path(jobs['claude-for-codex-general']['output'])
        collected = self.call('collect', self.iter)
        self.assertEqual([item['source'] for item in collected['findings']],
                         ['claude-for-codex-general', 'claude-general'])
        self.assertEqual(collected['substitutes'], {'codex-general': 'claude-for-codex-general'})
        text = (self.iter / 'collected.md').read_text()
        self.assertIn('(claude-for-codex-general)', text)
        self.assertNotIn('(codex-general)', text)
        self.stats_gate()
        stats = self.stats_rows()[-1]['collected']
        self.assertEqual(stats['bySource'], {'claude-for-codex-general': 1, 'claude-general': 1})
        self.assertEqual(stats['substitutes'], {'codex-general': 'claude-for-codex-general'})

        # 指摘が0件でも代役だったことを統計に残す。
        self.fake('claude', "print('問題なし')")
        self.call('review', self.iter)
        self.call('collect', self.iter)
        self.stats_gate()
        stats = self.stats_rows()[-1]['collected']
        self.assertEqual((stats['bySource'], stats['substitutes']),
                         ({}, {'codex-general': 'claude-for-codex-general'}))

        # 枠が戻れば同じ回の再実行でも次の回でも codex だけが動き、前の代役の出力を残さない。
        self.fake('codex', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')")
        self.assertTrue(substitute_output.exists())
        for directory in (self.iter, self.run / 'iter-2'):
            with self.subTest(directory=directory.name):
                if directory != self.iter:
                    self.call('prompts', directory)
                review = self.call('review', directory)
                self.assertEqual([job['source'] for job in review['reviewers']], ['claude-general', 'codex-general'])
                self.assertEqual((review['absent'], review['substitutes']), ([], {}))
        self.assertFalse(substitute_output.exists())

        # 前回の出力を消せなくても、そのジョブだけを欠席にして結果を残す。
        substitute_output.mkdir()
        review = self.call('review', self.iter)
        self.assertEqual(review['absent'], ['codex-general'])
        self.assertIn(substitute_output.name, review['reviewers'][1]['reason'])

    def test_stats_collected_substitutes_legacy_and_invalid(self):
        # 旧版が作った collected.json には substitutes がない。
        self.collection_fixture('問題なし')
        second = self.run / 'iter-2'
        collected = self.read_json(second / 'collected.json')
        for value, expected in ((None, {}), ([], None), ({'codex-general': 1}, None), ({' ': 'claude-for-codex-general'}, None)):
            with self.subTest(value=value):
                collected.pop('substitutes', None)
                if value is not None:
                    collected['substitutes'] = value
                self.write_json(second / 'collected.json', collected)
                output = self.stats_gate(second)
                if expected is None:
                    self.assertIn('invalid collected substitutes', output['statsError'])
                else:
                    self.assertEqual(self.stats_rows()[-1]['collected']['substitutes'], expected)

    def test_collect_no_findings_with_previous_diff(self):
        result = self.collection_fixture('問題なし', '--- a/a.py\n+++ b/a.py\n@@ -10 +10 @@\n-old\n+new\n')
        self.assertEqual(result['findings'], [])

    def test_task_generation_and_rules_stale_body(self):
        self.ready_diff()
        task = self.root / 'task.md'
        task.write_text('直す')
        self.call('task', self.iter, '--input', task)
        self.call('fixdiff', self.iter)
        self.fake('jev-guard', "import sys\nprint('candidate')\nsys.exit(10)\n")
        result = self.call('rules', self.iter, code=10)
        self.assertEqual(result['status'], 'candidates')
        (self.iter / 'fix-task.md').write_text('古い本文')
        result = self.call('rules', self.iter)
        self.assertEqual(result['reason'], 'stale delegation task')
        self.call('task', self.iter, '--input', self.root / 'missing', code=1)
        self.assertIn('missing', self.last_stderr)
        self.assertEqual(self.read_json(self.run / 'run.json')['taskSequence'], 2)
        self.call('fixdiff', self.iter)
        self.assertIn('task.json', self.call('rules', self.iter)['reason'])
        task.write_text(' \n')
        self.call('task', self.iter, '--input', task, code=1)
        self.assertIn('empty delegation task', self.last_stderr)
        self.assertFalse((self.iter / 'task.json').exists())

    def stats_rows(self):
        path = Path(self.env['XDG_DATA_HOME']) / 'multi-review/runs.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def stats_gate(self, directory=None, code=0):
        directory = directory or self.iter
        output = self.call('gate', directory, code=code)
        self.assertEqual(output, self.read_json(directory / 'gate.json'))
        return output

    def test_stats_carried_legacy_prompts_and_decision_sources(self):
        path = self.write_empty_carried()
        plan = self.call('prompts', self.iter)
        plan.pop('carried', None)
        self.write_json(self.iter / 'prompts.json', plan)
        self.add_decisions([self.decision(), self.decision(type='triage')])
        decisions_path = self.run / 'decisions.json'
        value = self.read_json(decisions_path)
        value['decisions'][0]['sources'] = ['user', 'carried']
        value['decisions'][1]['sources'] = ['carried']
        self.write_json(decisions_path, value)
        expected = {'from': self.read_json(path)['from'], 'rejected': 0, 'onHold': 0,
                    'shown': None, 'omitted': None, 'decisions': 2}
        self.stats_gate()
        row = self.stats_rows()[-1]
        self.assertEqual(row['carried'], expected)
        self.assertEqual(row['decisions'], {'policy': 1, 'triage': 0, 'withSources': 1})
        _, carried = self.write_carried_pair()
        carried['findings'].append(dict(carried['findings'][1], id='P3', originalId='F3'))
        self.write_json(path, carried)
        expected.update(rejected=1, onHold=2)
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['carried'], expected)
        (self.iter / 'prompts.json').unlink()
        count = len(self.stats_rows())
        self.stats_gate()
        rows = self.stats_rows()
        self.assertEqual(len(rows), count + 1)
        self.assertEqual(rows[-1]['carried'], expected)
        path.unlink()
        self.stats_gate()
        row = self.stats_rows()[-1]
        self.assertIsNone(row['carried'])
        self.assertEqual(row['decisions'], {'policy': 1, 'triage': 1, 'withSources': 2})

    def test_stats_invalid_carried_record_and_disabled(self):
        plan = self.call('prompts', self.iter)
        baseline = self.stats_gate()
        rows = self.stats_rows()
        self.assertIsNone(rows[-1]['carried'])
        del baseline['statsPath']
        path, value = self.write_carried_pair()
        record = {'from': value['from'], 'rejected': 1, 'onHold': 1, 'shown': 2, 'omitted': 0}
        plan_path = self.iter / 'prompts.json'

        def assert_stats_error(message):
            result = self.stats_gate()
            self.assertIn(message, result.pop('statsError'))
            self.assertEqual(result, baseline)
            self.assertEqual(self.stats_rows(), rows)

        for changes in ({'rejected': -1, 'shown': 0}, {'onHold': True}, {'shown': 2.0},
                        {'omitted': 1}, {'from': 'other-review'}, {'shown': None}):
            with self.subTest(changes=changes):
                self.write_json(plan_path, dict(plan, carried=dict(record, **changes)))
                assert_stats_error(f'{plan_path}: invalid carried stats')
        self.write_json(plan_path, dict(plan, carried=None))
        assert_stats_error(f'{plan_path}: invalid carried stats')
        self.write_json(plan_path, dict(plan, carried=record))
        path.unlink()
        assert_stats_error(f'{path}: carried file not found')
        path.write_text('{')
        assert_stats_error(f'{path}:')
        self.write_json(plan_path, plan)
        assert_stats_error(f'{path}:')
        plan_path.write_text('{')
        self.env['MR_NO_STATS'] = '1'
        self.assertEqual(self.stats_gate(), baseline)
        self.assertEqual(self.stats_rows(), rows)

    def test_stats_collected_mixed_empty_and_missing(self):
        patch = '--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n'
        self.collection_fixture(''.join(self.report(n) for n in (1, 2, 20, '-')), patch)
        second = self.run / 'iter-2'
        self.stats_gate(second)
        row = self.stats_rows()[-1]
        self.assertEqual(row['collected'], {'total': 4, 'near': 2, 'outside': 1, 'unknown': 1,
                                           'bySource': {'claude-general': 4}, 'substitutes': {}})
        self.assertEqual((row['reviewId'], row['cwd'], row['mode'], row['profile'], row['iteration']),
                         (self.run.name, str(self.repo), 'paths', 'default', 2))
        self.assertRegex(row['recordedAt'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$')
        self.fake('codex', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text("
                  + repr(self.report(1)) + ')')
        self.collection_fixture(self.report(1), patch)
        self.stats_gate(second)
        self.assertEqual(self.stats_rows()[-1]['collected']['bySource'], {'claude-general': 1, 'codex-general': 1})
        self.fake('codex', "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')")
        self.collection_fixture('問題なし')
        self.stats_gate(second)
        self.assertEqual(self.stats_rows()[-1]['collected'],
                         {'total': 0, 'near': 0, 'outside': 0, 'unknown': 0, 'bySource': {}, 'substitutes': {}})
        (second / 'collected.json').unlink()
        self.stats_gate(second)
        self.assertIsNone(self.stats_rows()[-1]['collected'])
        self.assertIsNone(self.stats_rows()[-1]['rules'])

    def test_stats_ledger_and_decisions_current_saved_values(self):
        self.fake_render_guard()
        for n in range(7):
            self.add(problem=str(n))
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'first')
        self.call('prompts', self.run / 'iter-2')
        self.call('ledger', self.run, 'fix', 'F2', 'F3', '--iteration', 2, '--summary', 'second')
        self.call('ledger', self.run, 'hold', 'F4', '--reason', 'later')
        self.call('ledger', self.run, 'reject', 'F5', 'F6', '--reason', 'excluded')
        self.add_decisions([self.decision(), self.decision(type='triage', body='再報告不要')])
        source = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        source.parent.mkdir(parents=True)
        self.write_json(source, self.decision(body='常設'))
        project = self.repo / '.multi-review/decisions.json'
        project.parent.mkdir()
        self.write_json(project, self.decision(body='常設'))
        other = self.root / 'standing-review'
        self.call('init', other, '--cwd', self.repo, '--path', '.')
        self.stats_gate(other / 'iter-1')
        self.assertEqual(self.stats_rows()[-1]['decisions'], {'policy': 1, 'triage': 0, 'withSources': 1})
        self.stats_gate(self.run / 'iter-2')
        self.assertEqual(self.stats_rows()[-1]['ledger'],
                         {'unresolved': 1, 'fixed': 3, 'on_hold': 1, 'rejected': 2, 'fixedThisIteration': 2})
        self.assertEqual(self.stats_rows()[-1]['decisions'], {'policy': 1, 'triage': 1, 'withSources': 0})
        renamed = self.run.with_name('renamed-review')
        self.run.rename(renamed)
        self.run = renamed
        self.iter = self.run / 'iter-1'
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['iteration'], 1)
        self.assertEqual(self.stats_rows()[-1]['ledger']['fixedThisIteration'], 1)

    def test_stats_diff_empty_headers_binary_and_missing(self):
        for patch, additions, deletions in [('', 0, 0),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n---old\n+++value\n\\ No newline at end of file\n', 1, 1),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n', 1, 1),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\rvalue\n+new\rvalue\n', 1, 1),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\nx\n', 0, 0),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n-b\n', 0, 2),
                ('--- a/a\n+++ b/a\n@@ -2 +2 @@\n-a\n', 0, 1),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n+extra\n', 1, 1),
                ('--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n--- a/next\n+++ b/next\n@@ -1 +1 @@\n-c\n+d\n', 2, 2),
                ('--- a/a\n+++ b/a\n@@ -1,2 +1,2 @@\n-a\n+b\n--- a/next\n+++ b/next\n@@ -1 +1 @@\n-c\n+d\n', 3, 3),
                ('--- a/a\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n', 0, 2),
                ('--- /dev/null\n+++ b/a\n@@ -0,0 +1,2 @@\n+a\n+b\n', 2, 0),
                ('diff --git a/a b/a\nBinary files a/a and b/a differ\n', 0, 0),
                (b'--- a/a\n+++ b/a\n@@ -1 +1 @@\n-\xff\n+\xfe\n', 1, 1),
                ('diff --git a/a b/b\nrename from a\nrename to b\n', 0, 0)]:
            with self.subTest(patch=patch):
                (self.iter / 'fix.diff').write_bytes(patch if isinstance(patch, bytes) else patch.encode())
                self.assertIn('statsPath', self.stats_gate())
                self.assertEqual(self.stats_rows()[-1]['fixDiff'],
                                 {'additions': additions, 'deletions': deletions, 'empty': not patch})
        (self.iter / 'fix.diff').unlink()
        self.stats_gate()
        self.assertIsNone(self.stats_rows()[-1]['fixDiff'])
        for body, line, near, additions in [('@@ -1 +1 @@\n-old\n+new\r@@ bad\n', 1, True, 1),
                ('@@ -1,2 +1,3 @@\n-old\n+new\r context\n+next\n same\n', 8, False, 2)]:
            with self.subTest(body=body):
                patch = '--- a/a.py\n+++ b/a.py\n' + body
                findings = self.collection_fixture(self.report(line), patch)['findings']
                self.assertIs(findings[0]['nearPreviousFix'], near)
                self.assertIn('statsPath', self.stats_gate())
                self.assertEqual(self.stats_rows()[-1]['fixDiff'],
                                 {'additions': additions, 'deletions': 1, 'empty': False})

    def test_prompts_refuses_invalid_hunks_with_ja_review(self):
        skill = self.ja_skill()
        run = self.read_json(self.run / 'run.json')
        self.write_json(self.run / 'run.json', dict(run, jaSkill=str(skill), paths=['target.py']))
        (self.repo / 'target.py').write_text('対象\n')
        (self.repo / 'a.py').write_text('前\n')
        self.add(file='a.py')
        self.call('snapshot', self.iter)
        (self.repo / 'a.py').write_text('後\n')
        patch = '--- a/a.py\n+++ b/a.py\n@@ bad @@\n'
        self.fake('diff', 'import sys\nif "a/a.py" in sys.argv: print(' +
                  repr(patch) + ', end="")\n')
        self.call('fixdiff', self.iter)
        self.assertEqual((self.iter / 'fix.diff').read_text(), patch)
        second = self.run / 'iter-2'
        # init で ja-review を有効にしていても、2回目以降の省略時は範囲計算をしないので不正なハンクで止まらない。
        self.write_json(self.run / 'run.json', dict(self.read_json(self.run / 'run.json'), jaReview=True))
        self.call('prompts', second)
        self.assertFalse((second / 'ja-review').exists())
        self.call('prompts', second, '--no-ja-review')
        self.assertTrue((second / 'prompts.json').is_file())
        before = {p: p.read_bytes() for p in (second / 'prompts.json', second / 'claude.prompt.md')}
        self.call('prompts', second, '--ja-review', code=1)
        self.assertEqual({p: p.read_bytes() for p in before if p.exists()}, before)
        self.assertIn('reconstructed re-review diff: invalid diff hunk', self.last_stderr)
        current = self.read_json(self.run / 'run.json')
        self.write_json(self.run / 'run.json', dict(current, excluded=['ja-review']))
        self.call('prompts', second, '--ja-review')
        self.assertTrue((second / 'prompts.json').is_file())
        self.write_json(self.run / 'run.json', current)

    def test_prompts_invalid_git_hunk_preserves_artifacts(self):
        self.changed_repository('--ja-review', '--ja-skill', self.ja_skill())
        self.call('prompts', self.iter)
        before = {p: p.read_bytes() for p in (self.iter / 'prompts.json', self.iter / 'claude.prompt.md')}
        patch = 'diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ bad @@\n'
        self.fake('git', 'import os,sys\n'
                  'if "diff" in sys.argv: print(' + repr(patch) + ', end=""); sys.exit(0)\n'
                  + 'os.execv(' + repr(shutil.which('git')) + ', ["git", *sys.argv[1:]])\n')
        self.call('prompts', self.iter, code=1)
        self.assertIn('git diff: invalid diff hunk', self.last_stderr)
        self.assertEqual({p: p.read_bytes() for p in before if p.exists()}, before)
        run = self.read_json(self.run / 'run.json')
        self.write_json(self.run / 'run.json', dict(run, mode='base', base='HEAD'))
        for command in ('diff', 'merge-base'):
            with self.subTest(command=command):
                self.fake('git', 'import os,sys\n'
                          'if ' + repr(command) + ' in sys.argv and "--name-only" not in sys.argv: '
                          'sys.exit("injected git failure")\n'
                          + 'os.execv(' + repr(shutil.which('git')) + ', ["git", *sys.argv[1:]])\n')
                self.call('prompts', self.iter, code=1)
                self.assertIn('injected git failure', self.last_stderr)
                self.assertNotIn('git diff: ', self.last_stderr)
                self.assertEqual({p: p.read_bytes() for p in before if p.exists()}, before)

    def test_stats_gate_branches_and_repeated_append(self):
        previous_umask = os.umask(0)
        try:
            output = self.stats_gate()
        finally:
            os.umask(previous_umask)
        self.assertEqual(stat.S_IMODE(Path(output['statsPath']).stat().st_mode), 0o600)
        self.assertEqual(self.stats_rows()[-1]['gate']['next'], 'abort')
        self.repository()
        self.call('snapshot', self.iter)
        self.call('fixdiff', self.iter)
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['gate']['next'], 'finish')
        (self.repo / 'a.txt').write_text('fixed\n')
        self.call('fixdiff', self.iter)
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['gate']['reason'], 'jev-guard not installed')
        for verdict, code, status in [(self.verdict(reason='oversized', oversized=True), 0, 'evaluated'),
                ({key: value for key, value in self.verdict(verdict='skippable', reviewPrompt='confirm', oversized=False).items()
                  if key != 'reason'}, 0, 'evaluated'),
                ({}, 2, 'awaiting_instruction'), ({}, 1, 'error'), ({}, 0, 'not_performed')]:
            with self.subTest(status=status, code=code):
                self.fake_gate(verdict, code)
                self.stats_gate(code=2 if code == 2 else 0)
                row = self.stats_rows()[-1]['gate']
                self.assertEqual(row['status'], status)
                self.assertEqual(row['oversized'], verdict.get('oversized'))
                self.assertEqual(row['verdict'], verdict.get('verdict'))
                self.assertEqual(row['verdictReason'], verdict.get('reason'))
        self.assertEqual(len(self.stats_rows()), 8)
        self.fake_gate(self.verdict(oversized='yes'))
        output = self.stats_gate()
        self.assertIn('invalid verdict oversized', output['statsError'])
        self.assertEqual((output['status'], output['next']), ('evaluated', 'caller_decision'))
        self.assertEqual(len(self.stats_rows()), 8)
        self.fake_render_guard()
        self.call('prompts', self.run / 'iter-2')
        self.call('prompts', self.run / 'iter-3')
        self.call('prompts', self.run / 'iter-4')
        self.call('prompts', self.run / 'iter-5')
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['gate']['next'], 'limit')

    def test_stats_copy_and_rules_counts(self):
        (self.repo / 'a').write_text('before\n')
        self.call('snapshot', self.iter)
        (self.repo / 'a').write_text('after\n')
        self.call('fixdiff', self.iter)
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['gate']['reason'], 'copy mode')
        for stdout, count in [('違反候補 3 件 / 2 ファイル、判定不能 0 件\n', 3),
                              ('候補1\n候補2\n違反候補 2 件 / 1 ファイル、判定不能 0 件\n', 2),
                              ('違反候補 2 件 / 1 ファイル、判定不能 0 件\n追記', None),
                              ('{"summary":{"violations":-1}}', None),
                              ('{"summary":{"violations":0}}', 0),
                              ('{"summary":{"violations":2.0}}', None),
                              ('{"summary":[]}', None), ('[]', None),
                              ('candidate', None), ('{"summary":{"violations":2}}', 2),
                              ('{"summary":{"violations":true}}', None)]:
            with self.subTest(stdout=stdout):
                self.write_json(self.iter / 'rules.json', {'status': 'candidates', 'stdout': stdout})
                self.stats_gate()
                self.assertEqual(self.stats_rows()[-1]['rules'], {'status': 'candidates', 'candidates': count})

        self.write_json(self.iter / 'rules.json', {'status': 'not_performed'})
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['rules'], {'status': 'not_performed', 'candidates': None})

    def test_stats_corrupt_artifact_and_unwritable_destination(self):
        for name, contents, message in [
                ('collected.json', '{', 'Expecting property name'),
                ('collected.json', b'\xff', 'utf-8'),
                ('collected.json', '{"findings":{}}', 'invalid collected findings'),
                ('collected.json', '{"findings":[{"source":"x","nearPreviousFix":1}]}', 'invalid collected findings'),
                ('collected.json', 'null', 'invalid stats artifact: collected.json'),
                ('collected.json', '{"findings":[],"findings":[]}', 'duplicate JSON key'),
                ('collected.json', '{"findings":[[]]}', 'invalid collected findings'),
                ('collected.json', '{"findings":[{"source":"x"}]}', 'invalid collected findings'),
                ('rules.json', '{"status":1}', 'invalid rules stats'),
                ('rules.json', '{"status":"clear","stdout":[]}', 'invalid rules stats'),
                ('decisions.json', '[]', 'invalid decisions fields or identity'),
                ('decisions.json', '{"reviewId":"other","decisions":[]}', 'invalid decisions fields or identity'),
                ('findings.json', '{}', 'invalid ledger fields'),
                ('fix.diff', '--- a/a\n+++ b/a\n@@ bad @@\n', 'invalid diff hunk')]:
            with self.subTest(name=name, contents=contents):
                path = (self.run if name in ('decisions.json', 'findings.json') else self.iter) / name
                original = path.read_bytes() if path.exists() else None
                path.write_bytes(contents if isinstance(contents, bytes) else contents.encode())
                try:
                    output = self.stats_gate()
                    self.assertIn(message, output['statsError'])
                    if name == 'collected.json' and contents in ('{', b'\xff'):
                        self.assertIn(str(path), output['statsError'])
                    self.assertNotIn('statsPath', output)
                    self.assertEqual(self.stats_rows(), [])
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)
        for name in ('collected.json', 'fix.diff', 'decisions.json'):
            with self.subTest(link=name):
                path = (self.run if name == 'decisions.json' else self.iter) / name
                path.symlink_to(self.root / 'missing')
                try:
                    output = self.stats_gate()
                    self.assertIn(str(path), output['statsError'])
                    self.assertNotIn('statsPath', output)
                    self.assertEqual(self.stats_rows(), [])
                    if name == 'decisions.json':
                        for args in [('decisions', self.run, 'render'), ('prompts', self.iter)]:
                            with self.subTest(command=args[0]):
                                self.call(*args, code=1)
                                self.assertIn(str(path), self.last_stderr)
                finally:
                    path.unlink()
        self.ready_diff()
        self.fake_gate({}, code=2)
        Path(self.env['XDG_DATA_HOME']).write_text('not a directory')
        output = self.stats_gate(code=2)
        self.assertIn('Not a directory', output['statsError'])
        self.assertEqual(output['next'], 'awaiting_instruction')
        Path(self.env['XDG_DATA_HOME']).unlink()
        path = Path(self.env['XDG_DATA_HOME']) / 'multi-review/runs.jsonl'
        path.mkdir(parents=True)
        output = self.stats_gate(code=2)
        self.assertIn('Is a directory', output['statsError'])
        self.assertNotIn('statsPath', output)
        self.assertEqual(output['next'], 'awaiting_instruction')

    def test_stats_disabled_never_touches_destination(self):
        Path(self.env['XDG_DATA_HOME']).write_text('not a directory')
        self.env['MR_NO_STATS'] = '1'
        output = self.stats_gate()
        self.assertNotIn('statsError', output)
        self.assertNotIn('statsPath', output)
        self.assertEqual(output['next'], 'abort')
        Path(self.env['XDG_DATA_HOME']).unlink()
        for value in ('true', ''):
            with self.subTest(value=value):
                self.env['MR_NO_STATS'] = value
                self.assertIn('statsPath', self.stats_gate())
        self.assertEqual(len(self.stats_rows()), 2)

    def test_stats_xdg_fallback_and_unresolvable_home(self):
        fallback = Path(self.env['HOME']) / '.local/share/multi-review/runs.jsonl'
        for xdg in (None, '', 'relative'):
            with self.subTest(xdg=xdg):
                if xdg is None:
                    self.env.pop('XDG_DATA_HOME', None)
                else:
                    self.env['XDG_DATA_HOME'] = xdg
                output = self.stats_gate()
                self.assertEqual(output['statsPath'], str(fallback))
        self.assertEqual(len(fallback.read_text().splitlines()), 3)
        for home in ('relative', ''):
            with self.subTest(home=home):
                self.env['HOME'] = home
                self.assertIn('cannot resolve an absolute home directory', self.stats_gate()['statsError'])
        self.assertEqual(len(fallback.read_text().splitlines()), 3)
        self.env.pop('HOME')
        launcher = """import pwd,runpy,sys
from unittest.mock import patch
sys.argv = sys.argv[1:]
with patch.object(pwd, 'getpwuid', side_effect=KeyError('no home')):
    runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI), 'gate', str(self.iter)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('cannot resolve an absolute home directory', json.loads(result.stdout)['statsError'])

    def test_stats_write_failure_short_write_and_gate_save_failure(self):
        self.ready_diff()
        self.fake_gate({}, code=2)
        launcher = """import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import mr
kind = sys.argv.pop(1)
def write(fd, data):
    if kind == 'short':
        return len(data) - 1
    raise OSError('injected stats write failure')
with patch.object(mr.os, 'write', write):
    sys.exit(mr.main())
"""
        for kind in ('short', 'error'):
            with self.subTest(kind=kind):
                result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), kind,
                                         'gate', str(self.iter)], env=self.env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output, self.read_json(self.iter / 'gate.json'))
                self.assertIn('short stats write' if kind == 'short' else 'injected stats write failure', output['statsError'])
                self.assertNotIn('statsPath', output)
                self.assertEqual(output['next'], 'awaiting_instruction')
        self.fail_replacement(self.iter / 'gate.json', 'gate', self.iter)
        self.assertEqual(len(self.stats_rows()), 1)
        self.assertEqual(self.stats_rows()[0]['gate']['status'], 'awaiting_instruction')

    def test_stats_handler_preconditions_and_missing_artifacts(self):
        self.add_decisions(self.decision())
        ledger = (self.run / 'findings.json').read_bytes()
        (self.run / 'findings.json').unlink()
        output = self.stats_gate()
        self.assertIn('findings.json', output['statsError'])
        self.assertEqual(self.stats_rows(), [])
        (self.run / 'findings.json').write_bytes(ledger)
        original = (self.run / 'decisions.json').read_bytes()
        value = self.read_json(self.run / 'decisions.json')
        value['decisions'][0]['body'] = 1
        self.write_json(self.run / 'decisions.json', value)
        self.assertIn('invalid decision strings', self.stats_gate()['statsError'])
        (self.run / 'decisions.json').unlink()
        self.assertIn('import receipt without decision', self.stats_gate()['statsError'])
        (self.run / 'decisions.json').write_bytes(original)
        self.call('decisions', self.run, 'remove', 'D1')
        (self.run / 'decisions.json').unlink()
        output = self.stats_gate()
        self.assertIn('statsPath', output)
        self.assertEqual(self.stats_rows()[-1]['decisions'], {'policy': 0, 'triage': 0, 'withSources': 0})
        self.call('gate', self.run / 'iter-6', code=1)
        with (self.run / '.mr.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.call('gate', self.iter, code=1)
        (self.run / 'run.json').write_text('{}')
        self.call('gate', self.iter, code=1)
        self.assertEqual(len(self.stats_rows()), 1)

    def test_gate_eligibility_and_api_key_wait(self):
        self.ready_diff()
        self.fake_render_guard()
        self.add(file='a.txt')
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'fixed')
        self.fake_gate(self.verdict())
        result = self.call('gate', self.iter)
        self.assertTrue(result['overruleEligible'])
        self.assertEqual(len(result['grounds']), 2)
        self.assertEqual([g['kind'] for g in result['grounds']], ['newRisk', 'section'])
        # fix_not_resolved なのに指摘・未対応の根拠がなく、新リスクの根拠だけなので覆せない。
        self.fake_gate(self.verdict(reason='fix_not_resolved'))
        self.assertFalse(self.call('gate', self.iter)['overruleEligible'])
        self.fake_gate(self.verdict(reason='no_fixed_findings'))
        self.assertFalse(self.call('gate', self.iter)['overruleEligible'])
        self.fake_gate({}, code=2)
        result = self.call('gate', self.iter, code=2)
        self.assertEqual(result['status'], 'awaiting_instruction')
        self.assertEqual(result['next'], 'awaiting_instruction')
        self.assertEqual(result['reason'], 'api key missing')

    def test_gate_invalid_json_and_tampered_diff(self):
        self.ready_diff()
        self.fake_gate({'verdict': 'unknown'})
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'invalid gate verdict or ID')
        self.assertEqual(result['next'], 'rereview')
        (self.iter / 'snapshot.mode').write_text('copy')
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'diff mode changed')
        self.assertEqual(result['next'], 'abort')
        (self.iter / 'snapshot.mode').write_text('tree')
        tree = (self.iter / 'after.tree').read_bytes()
        (self.iter / 'after.tree').write_text('changed')
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'after tree changed')
        self.assertEqual(result['next'], 'abort')
        (self.iter / 'after.tree').write_bytes(tree)
        (self.iter / 'fix.diff').write_text('tampered')
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'diff changed after generation')
        self.assertEqual(result['next'], 'abort')

    def test_ledger_reject_hold_update_and_reason_constraints(self):
        self.add()
        self.add(problem='別の指摘')
        original = (self.run / 'findings.json').read_bytes()
        self.call('ledger', self.run, 'fix', 'F1', 'F99', '--iteration', 1, '--summary', 'fix', code=1)
        self.assertIn('unknown finding ID', self.last_stderr)
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        result = self.call('ledger', self.run, 'fix', 'F1', 'F2', '--iteration', 1, '--summary', 'fix')
        self.assertEqual(result['ids'], ['F1', 'F2'])
        self.assertTrue(all(i['status'] == 'fixed' for i in self.read_json(self.run / 'findings.json')['findings']))
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '規約どおり')
        self.assertIn('規約どおり', (self.run / 'ledger.md').read_text(encoding='utf-8'))
        self.call('ledger', self.run, 'hold', 'F1', '--reason', '確認待ち')
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', '直した')
        item = self.read_json(self.run / 'findings.json')['findings'][0]
        self.assertNotIn('reason', item)
        patch = self.root / 'patch.json'
        self.write_json(patch, {'file': '別.py', 'line': None, 'problem': '全体'})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        item = self.read_json(self.run / 'findings.json')['findings'][0]
        self.assertEqual((item['line'], item['problem']), (1, '［行なし］全体'))
        self.write_json(patch, {'problem': '更新した本文'})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        item = self.read_json(self.run / 'findings.json')['findings'][0]
        self.assertEqual((item['line'], item['problem']), (1, '［行なし］更新した本文'))
        for action in ('reject', 'hold'):
            with self.subTest(action=action):
                self.call('ledger', self.run, action, 'F1', '--reason', '確認')
                item = self.read_json(self.run / 'findings.json')['findings'][0]
                self.assertNotIn('fixSummary', item)
                self.assertNotIn('fixedIteration', item)
                self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', '直した')
        original = (self.run / 'findings.json').read_bytes()
        for argv, reason in [(('reject', 'F1', '--reason', ''), 'reason required'),
                             (('hold', 'F1'), 'reason required'),
                             (('fix', 'F1', '--iteration', 2, '--summary', 'x'), 'fix iteration must be current'),
                             (('fix', 'F1', '--iteration', 1, '--summary', ''), 'fix summary required'),
                             (('fix', 'F99', '--iteration', 1, '--summary', 'x'), 'unknown finding ID')]:
            with self.subTest(argv=argv):
                self.call('ledger', self.run, *argv, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        for line in (0, -1, True, 1.5, '3', [], {}):
            with self.subTest(line=line):
                self.write_json(patch, {'line': line})
                self.call('ledger', self.run, 'update', 'F1', '--input', patch, code=1)
                self.assertIn('line must be a positive integer', self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        for changes, reason in [({'severity': 'high'}, 'invalid severity or status'),
                                ({'file': ''}, 'empty finding string'),
                                ({'source': ''}, 'empty finding string')]:
            with self.subTest(changes=changes):
                self.write_json(patch, changes)
                self.call('ledger', self.run, 'update', 'F1', '--input', patch, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_ledger_invalid_json_unknown_fields_status_and_types(self):
        target = self.run / 'findings.json'
        valid = target.read_bytes()
        for broken in ['{', '{"reviewId":"r","reviewId":"s","iteration":1,"findings":[]}']:
            with self.subTest(broken=broken):
                target.write_text(broken)
                try:
                    self.call('ledger', self.run, 'render', code=1)
                    self.assertIn('duplicate JSON key' if 'reviewId' in broken else 'Expecting property name',
                                  self.last_stderr)
                    self.assertEqual(target.read_text(encoding='utf-8'), broken)
                finally:
                    target.write_bytes(valid)
        for changes, reason in [({'unknown': 1}, 'unknown finding fields'),
                                ({'status': 'held'}, 'invalid severity or status'),
                                ({'line': True}, 'line must be a positive integer'),
                                ({'line': 0}, 'line must be a positive integer'),
                                ({'line': -1}, 'line must be a positive integer'),
                                ({'line': '3'}, 'line must be a positive integer'),
                                ({'line': 1.5}, 'line must be a positive integer'),
                                ({'source': ''}, 'empty finding string'),
                                ({'reason': None}, 'invalid reason'),
                                ({'fixSummary': 1}, 'invalid fixSummary'),
                                ({'severity': 'high'}, 'invalid severity or status'),
                                ({'status': 'unresolved', 'fixedIteration': 1}, 'invalid fixedIteration'),
                                ({'status': 'fixed', 'fixedIteration': 2}, 'invalid fixedIteration')]:
            with self.subTest(changes=changes):
                source = self.root / 'bad.json'
                self.write_json(source, self.finding(**changes))
                self.call('ledger', self.run, 'add', '--input', source, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual(target.read_bytes(), valid)
        for key in ('problem', 'line'):
            with self.subTest(missing=key):
                item = self.finding()
                del item[key]
                self.write_json(self.root / 'bad.json', item)
                self.call('ledger', self.run, 'add', '--input', self.root / 'bad.json', code=1)
                self.assertIn('line and problem required', self.last_stderr)
                broken = self.read_json(target)
                broken['findings'] = [dict(self.finding(), id='F1')]
                del broken['findings'][0][key]
                self.write_json(target, broken)
                try:
                    self.call('ledger', self.run, 'render', code=1)
                    self.assertIn('missing finding fields', self.last_stderr)
                finally:
                    target.write_bytes(valid)

    def test_duplicate_id_and_same_location_different_problem(self):
        self.add(id='F1')
        self.add(problem='別の不備')
        self.assertEqual(len(self.read_json(self.run / 'findings.json')['findings']), 2)
        source = self.root / 'duplicate.json'
        self.write_json(source, self.finding(id='F1'))
        self.call('ledger', self.run, 'add', '--input', source, code=1)
        self.assertIn('duplicate finding ID', self.last_stderr)

    def test_concurrent_mutation_refused(self):
        with (self.run / '.mr.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.call('ledger', self.run, 'render', code=1)
            self.assertIn('another command is updating this review', self.last_stderr)

    def test_ledger_failed_atomic_replacement_keeps_original(self):
        self.add()
        target = self.run / 'findings.json'
        original = target.read_bytes()
        self.fail_replacement(target, 'ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'fix')
        self.assertEqual(target.read_bytes(), original)
        source = self.root / 'input.json'
        self.write_json(source, self.finding(problem='次の指摘'))
        self.fail_replacement(self.run / 'run.json', 'ledger', self.run, 'add', '--input', source)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self.call('ledger', self.run, 'add', '--input', source)['ids'], ['F2'])
        self.assertEqual(self.call('ledger', self.run, 'add', '--input', source)['ids'], ['F2'])
        original = target.read_bytes()
        self.fail_replacement(self.run / 'run.json', 'prompts', self.run / 'iter-2')
        self.assertEqual(target.read_bytes(), original)
        self.assertFalse((self.run / 'iter-2/prompts.json').exists())
        self.write_json(source, self.finding(problem='割り込み中の追加'))
        save = mr.save_json
        def interrupted_save(path, value):
            if path == self.run / 'run.json':
                raise KeyboardInterrupt
            return save(path, value)
        for argv in [('ledger', self.run, 'add', '--input', source),
                     ('prompts', self.run / 'iter-2')]:
            with self.subTest(argv=argv):
                saved = [(self.run / name).read_bytes() for name in ('run.json', 'findings.json')]
                with patch.object(sys, 'argv', ['mr', *map(str, argv)]), \
                        patch.dict(os.environ, self.env), patch.object(mr, 'save_json', interrupted_save), \
                        patch.object(mr.signal, 'signal'), \
                        redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(mr.main(), 1)
                self.assertIn('interrupted', stderr.getvalue())
                self.assertEqual([(self.run / name).read_bytes() for name in ('run.json', 'findings.json')], saved)

    def test_snapshot_index_flags_ignored_and_untracked(self):
        self.repository()
        (self.repo / '.gitignore').write_text('*.ignored\n')
        (self.repo / 'tracked.ignored').write_text('old\n')
        self.git('add', '-f', 'tracked.ignored')
        self.git('commit', '-m', 'ignored tracked')
        self.git('update-index', '--assume-unchanged', 'a.txt')
        self.git('update-index', '--skip-worktree', 'tracked.ignored')
        index_path = Path(self.git('rev-parse', '--git-path', 'index').decode().strip())
        index_path = self.repo / index_path
        index = index_path.read_bytes()
        (self.repo / 'tracked.ignored').write_text('tracked change\n')
        (self.repo / 'a.txt').write_text('flagged change\n')
        (self.repo / 'outside.ignored').write_text('ignored\n')
        (self.repo / 'new.txt').write_text('new\n')
        self.call('snapshot', self.iter)
        tree = (self.iter / 'snapshot.tree').read_text(encoding='utf-8').strip()
        self.assertEqual(self.git('cat-file', '-p', tree + ':a.txt'), b'flagged change\n')
        self.assertEqual(self.git('cat-file', '-p', tree + ':tracked.ignored'), b'tracked change\n')
        self.assertIn(b'new.txt', self.git('ls-tree', '-r', tree))
        self.assertNotIn(b'outside.ignored', self.git('ls-tree', '-r', tree))
        self.assertEqual(index_path.read_bytes(), index)

    def test_worktree_snapshot_and_clean_filter(self):
        self.repository()
        self.git('config', 'filter.upper.clean', 'tr a-z A-Z')
        self.git('config', 'filter.upper.smudge', 'cat')
        (self.repo / '.gitattributes').write_text('a.txt filter=upper\n')
        self.call('snapshot', self.iter)
        tree = (self.iter / 'snapshot.tree').read_text(encoding='utf-8').strip()
        self.assertEqual(self.git('cat-file', '-p', tree + ':a.txt'), b'ORIGINAL\n')
        checkout = self.root / 'worktree'
        self.git('worktree', 'add', '-b', 'work', str(checkout))
        run = self.read_json(self.run / 'run.json')
        run['cwd'] = str(checkout)
        self.write_json(self.run / 'run.json', run)
        second = self.run / 'iter-2'
        second.mkdir()
        self.call('snapshot', second)
        self.assertTrue((second / 'snapshot.tree').is_file())

    def test_nested_git_falls_back_to_copy_and_failure_is_not_saved(self):
        self.repository()
        (self.repo / 'a.txt').write_text('review change\n')
        nested = self.repo / 'nested'
        nested.mkdir()
        self.git('init', str(nested))
        result = self.call('snapshot', self.iter)
        self.assertEqual(result['mode'], 'copy')
        self.assertIn('git', result['treeError'])
        self.assertTrue((self.iter / 'snapshot/a.txt').is_file())

    def test_copy_destination_collision_failure_is_explicit(self):
        self.repository()
        unreadable = self.repo / 'private'
        unreadable.write_text('secret')
        self.fail_tree_generation()
        (self.iter / 'snapshot').write_text('collision')
        self.call('snapshot', self.iter, code=1)
        self.assertIn('File exists', self.last_stderr)
        self.assertFalse((self.iter / 'snapshot.mode').exists())

    def test_unusual_paths_and_tree_binary_crlf_no_final_newline(self):
        self.repository()
        names = ['日本語 空白.txt', "quote'\"$.txt", '改\n行.txt', '-leading.txt']
        for name in names:
            (self.repo / name).write_bytes(b'a\r\nb')
        (self.repo / 'binary').write_bytes(b'a\0b')
        (self.repo / 'link').symlink_to('a.txt')
        self.call('snapshot', self.iter)
        for name in names:
            (self.repo / name).write_bytes(b'new\r\nvalue')
        (self.repo / 'binary').write_bytes(b'c\0d')
        (self.repo / 'link').unlink()
        (self.repo / 'link').symlink_to('binary')
        self.call('fixdiff', self.iter)
        patch = (self.iter / 'fix.diff').read_bytes()
        self.assertIn(b'No newline at end of file', patch)
        self.assertIn(b'Binary files', patch)
        report = ''.join(self.report(1, path=json.dumps(name, ensure_ascii=False)) for name in names)
        findings = self.collection_fixture(report, patch.decode('utf-8'))['findings']
        self.assertEqual({finding['file'] for finding in findings}, set(names))
        self.assertTrue(all(finding['nearPreviousFix'] for finding in findings))
        self.assertIn(b'+binary', patch)

    def test_fixdiff_failed_tree_generation_invalidates_old_output(self):
        self.ready_diff()
        (self.repo / 'bad').write_text('x')
        self.fail_tree_generation()
        self.call('fixdiff', self.iter, code=1)
        self.assertIn('injected tree failure', self.last_stderr)
        self.assertFalse((self.iter / 'after.tree').exists())
        self.assertFalse((self.iter / 'fixdiff.json').exists())

    def test_copy_diff_binary_symlink_and_missing_manifest(self):
        self.repository()
        self.use_copy_mode(['a.txt', 'binary', 'link'])
        (self.repo / 'binary').write_bytes(b'a\0b')
        (self.repo / 'link').symlink_to('a.txt')
        self.call('snapshot', self.iter)
        self.assertTrue((self.iter / 'snapshot/link').is_symlink())
        (self.repo / 'binary').write_bytes(b'c\0d')
        (self.repo / 'a.txt').write_text('fixed\n')
        (self.repo / 'link').unlink()
        (self.repo / 'link').write_text('a.txt\n')
        self.call('fixdiff', self.iter)
        text = (self.iter / 'fix.diff').read_text(encoding='utf-8')
        self.assertIn('Binary files', text)
        self.assertIn('old mode 120000\nnew mode 100644', text)
        result = self.collection_fixture(self.report(1, path='a.txt') + self.report(1, path='binary'), text)
        self.assertIs(result['findings'][0]['nearPreviousFix'], True)
        self.assertIsNone(result['findings'][1]['nearPreviousFix'])
        (self.repo / 'binary').write_bytes(b'e\0f')
        result = self.call('fixdiff', self.iter, '--after-check')
        self.assertTrue(result['changed'])
        self.assertEqual((self.iter / 'fix.diff').read_text(encoding='utf-8'), text)
        second = self.run / 'iter-2'
        self.call('snapshot', second)
        (self.repo / 'link').unlink()
        (self.repo / 'link').symlink_to('new-target')
        self.call('fixdiff', second)
        text = (second / 'fix.diff').read_text()
        self.assertIn('old mode 100644\nnew mode 120000', text)
        self.assertIn('+new-target', text)
        (second / 'snapshot.files').unlink()
        self.call('fixdiff', second, code=1)
        self.assertIn('snapshot.files', self.last_stderr)

    def test_copy_diff_missing_external_diff_is_error(self):
        self.repository()
        self.use_copy_mode(['a.txt'])
        self.call('snapshot', self.iter)
        (self.bin / 'diff').unlink()
        self.call('fixdiff', self.iter, code=1)
        self.assertIn("'diff'", self.last_stderr)

    def test_after_check_no_change_and_missing_baseline(self):
        self.repository()
        self.call('snapshot', self.iter)
        self.call('fixdiff', self.iter, '--after-check', code=1)
        self.assertIn('after-check requires one fresh fixdiff', self.last_stderr)
        self.call('fixdiff', self.iter)
        self.assertFalse(self.call('fixdiff', self.iter, '--after-check')['changed'])

    def test_init_clean_repository_empty_scope_and_missing_branch(self):
        self.repository()
        self.initialize(code=1)
        self.assertIn('empty review scope', self.last_stderr)
        self.assertFalse((self.run / 'run.json').exists())
        self.assertFalse((self.run / 'findings.json').exists())
        self.git('branch', '-m', 'topic')
        self.call('init', self.run, '--cwd', self.repo, code=1)
        self.assertEqual(self.last_stderr.strip(), 'default branch not found; specify target')

    def test_init_default_branch_priority_and_base_rereview_cumulative_scope(self):
        self.repository()
        self.git('checkout', '-b', 'master')
        (self.repo / 'a.txt').write_text('master change\n')
        self.git('commit', '-am', 'master')
        main = self.git('rev-parse', 'main').decode().strip()
        self.git('checkout', '-b', 'topic', 'main')
        (self.repo / 'a.txt').write_text('committed base change\n')
        self.git('commit', '-am', 'topic')
        self.initialize('--roles', '', '--ja-review')
        self.assertEqual(self.read_json(self.run / 'run.json')['mode'], 'base')
        self.assertEqual(self.read_json(self.run / 'run.json')['base'], main)
        self.assertEqual(self.read_json(self.run / 'run.json')['baseSummary'], 'base: topic, main; 1 files')
        self.call('prompts', self.iter, '--roles', 'bug-hunt', '--no-ja-review')
        (self.repo / 'additional.txt').write_text('new fix\n')
        second = self.run / 'iter-2'
        self.call('prompts', second)
        saved = self.read_json(self.run / 'run.json')
        self.assertEqual(saved['roles'], ['bug-hunt'])
        self.assertTrue(saved['jaReview'])
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('+committed base change', text)
        self.assertIn('new fix', text)
        self.assertIn('additional.txt', text)
        self.assertEqual(self.read_json(self.run / 'findings.json')['iteration'], 2)
        for command in ('snapshot', 'task', 'fixdiff', 'review', 'rules', 'gate', 'collect'):
            for name in ('iter-0', 'iter-9', 'typo'):
                with self.subTest(command=command, name=name):
                    directory = self.run / name
                    options = ['--input', self.root / 'missing'] if command == 'task' else []
                    self.call(command, directory, *options, code=1)
                    self.assertIn('iteration must be iter-1 through', self.last_stderr)
                    self.assertFalse(directory.exists())
        self.call('prompts', self.run / 'iter-4', code=1)
        self.assertIn('invalid iteration transition', self.last_stderr)
        self.call('prompts', self.iter, code=1)
        self.assertIn('invalid iteration transition', self.last_stderr)
        for number in (0, mr.MAX_ITERATIONS + 1):
            with self.subTest(number=number):
                directory = self.run / f'iter-{number}'
                self.call('prompts', directory, code=1)
                self.assertIn('iteration must be iter-1 through', self.last_stderr)
                self.assertFalse((directory / 'prompts.json').exists())
        self.assertEqual(self.read_json(self.run / 'findings.json')['iteration'], 2)

    def test_init_origin_head_precedes_main(self):
        self.repository()
        self.git('checkout', '-b', 'topic')
        (self.repo / 'a.txt').write_text('topic\n')
        self.git('commit', '-am', 'topic')
        origin = self.git('rev-parse', 'HEAD').decode().strip()
        self.git('update-ref', 'refs/remotes/origin/trunk', 'HEAD')
        (self.repo / 'a.txt').write_text('next topic\n')
        self.git('commit', '-am', 'next')
        self.git('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/trunk')
        run = self.initialize()
        self.assertEqual(run['base'], origin)
        self.assertIn('topic, refs/remotes/origin/trunk;', run['baseSummary'])
        self.git('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/missing')
        self.assertEqual(self.initialize()['base'], self.git('rev-parse', 'main').decode().strip())
        remote = os.fsdecode(b'refs/remotes/origin/trunk-\xff')
        branch = os.fsdecode(b'topic-\xfe')
        self.git('update-ref', remote, origin)
        self.git('symbolic-ref', 'refs/remotes/origin/HEAD', remote)
        self.git('branch', '-m', branch)
        run = self.initialize()
        self.assertEqual(run['base'], origin)
        self.assertIn(branch + ', ' + remote + ';', run['baseSummary'])

    def test_init_explicit_paths_non_git_and_no_head_prompts(self):
        (self.repo / '日本語.txt').write_text('本文\n')
        self.initialize('--path', '日本語.txt', '--roles', '')
        self.call('prompts', self.iter)
        self.assertIn('日本語.txt', (self.iter / 'claude.prompt.md').read_text(encoding='utf-8'))
        self.assertFalse(self.read_json(self.run / 'run.json')['git'])
        self.add(file='日本語.txt')
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '検討済み')
        second = self.run / 'iter-2'
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('検討済み', text)
        self.assertNotIn('=== FILE:', text)
        self.assertNotIn('本文', text)

    def test_init_subdirectory_and_literal_pathspecs(self):
        self.repository()
        sub = self.repo / 'sub'
        sub.mkdir()
        for name in ('file[1]*?.txt', 'file1extra.txt'):
            (sub / name).write_text('original\n')
        self.git('add', '.')
        self.git('commit', '-m', 'paths')
        target = self.root / 'sub-review'
        run = self.call('init', target, '--cwd', sub, '--path', 'file[1]*?.txt', '--roles', '')
        self.assertEqual(run['cwd'], str(self.repo))
        self.assertEqual(run['paths'], ['sub/file[1]*?.txt'])
        first = target / 'iter-1'
        self.call('prompts', first)
        self.call('snapshot', first)
        (sub / 'file[1]*?.txt').write_text('literal fix\n')
        self.call('fixdiff', first)
        second = target / 'iter-2'
        patch = (first / 'fix.diff').read_bytes()
        (first / 'fix.diff').write_text('tampered')
        self.call('prompts', second, code=1)
        self.assertIn('diff changed after generation', self.last_stderr)
        (first / 'fix.diff').write_bytes(patch)
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text()
        self.assertIn('+literal fix', text)
        self.assertNotIn('file1extra.txt', text)

    def test_non_utf8_names_preserve_paths_in_prompts_ledger_and_copy_diff(self):
        self.repository()
        renamed = self.root / os.fsdecode(b'review-\xfe')
        self.run.rename(renamed)
        self.run = renamed
        self.iter = renamed / 'iter-1'
        name = os.fsdecode(b'bad-\xff.txt')
        (self.repo / name).write_text('日本語\n')
        self.initialize('--path', name, '--ja-review', '--ja-skill', self.ja_skill(),
                        '--roles', '', '--diff-budget', '1')
        self.call('prompts', self.iter)
        text = (self.iter / 'claude.prompt.md').read_text()
        self.assertIn('\\udcff', text)
        self.fake('claude', 'print(' + repr(self.report(1, path=mr.display_path(name))) + ')')
        self.call('review', self.iter)
        self.assertEqual(self.call('collect', self.iter)['findings'][0]['file'], name)
        self.assertIn('\\udcfe', (self.iter / 'collected.md').read_text())
        self.add(file=name)
        self.assertEqual(self.read_json(self.run / 'findings.json')['findings'][0]['file'], name)
        self.use_copy_mode([name])
        self.call('snapshot', self.iter)
        (self.repo / name).write_text('修正\n')
        self.call('fixdiff', self.iter)
        self.assertIn('\\377', (self.iter / 'fix.diff').read_text())
        self.git('add', '.')
        self.git('commit', '-m', 'non-utf8')
        (self.repo / name).write_text('再修正\n')
        run = self.read_json(self.run / 'run.json')
        run.update(git=True, mode='uncommitted', paths=[])
        self.write_json(self.run / 'run.json', run)
        plan = self.call('prompts', self.run / 'iter-2', '--ja-review')
        text = (self.run / 'iter-2/claude.prompt.md').read_text()
        self.assertNotIn('\ufffd', text)
        self.assertIn('\\udcfe', text)
        self.assertNotIn('\ufffd', (self.run / 'iter-2/target.diff').read_text())
        self.assertTrue(any(job['source'] == 'ja-review' for job in plan['reviewers']))

    def test_committed_gitlink_snapshot_copies_nested_content(self):
        self.repository()
        nested = self.repo / 'nested'
        self.git('init', '-b', 'main', str(nested))
        for args in [('config', 'user.email', 'test@example.invalid'),
                     ('config', 'user.name', 'Test')]:
            self.git('-C', str(nested), *args)
        (nested / 'file').write_text('before\n')
        self.git('-C', str(nested), 'add', '.')
        self.git('-C', str(nested), 'commit', '-m', 'nested')
        self.git('add', 'nested')
        self.git('commit', '-m', 'gitlink')
        (nested / 'file').write_text('inside only\n')
        self.initialize()
        result = self.call('snapshot', self.iter)
        self.assertEqual(result['mode'], 'copy')
        self.assertIn('cannot snapshot gitlink', result['treeError'])
        self.assertEqual((self.iter / 'snapshot/nested/file').read_text(), 'inside only\n')
        (nested / 'file').write_text('fixed inside\n')
        self.assertFalse(self.call('fixdiff', self.iter)['empty'])
        self.assertIn('+fixed inside', (self.iter / 'fix.diff').read_text())
        for mode in ('uncommitted', 'base', 'paths'):
            with self.subTest(mode=mode):
                run = self.read_json(self.run / 'run.json')
                run.update(mode=mode, base=os.fsdecode(self.git('rev-parse', 'HEAD')).strip(),
                           paths=['nested'] if mode == 'paths' else [])
                self.write_json(self.run / 'run.json', run)
                second = self.run / 'iter-2'
                self.call('prompts', second, '--roles', '')
                self.assertIn('+fixed inside', (second / 'claude.prompt.md').read_text())
                self.assertIn('nested/file', self.read_json(second / 'target.json')['files'])
        self.call('snapshot', second)
        self.assertIn(b'nested/file\0', (second / 'snapshot.files').read_bytes())

    def test_no_head_prompts_embed_all_files(self):
        self.repository(commit=False)
        self.initialize('--roles', '')
        self.call('prompts', self.iter)
        self.assertIn('original', (self.iter / 'claude.prompt.md').read_text(encoding='utf-8'))

    def test_init_invalid_configuration_and_roots(self):
        saved = [(self.run / name).read_bytes() for name in ('run.json', 'findings.json')]
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', code=1)
        self.assertIn('review already initialized', self.last_stderr)
        self.assertEqual([(self.run / name).read_bytes() for name in ('run.json', 'findings.json')], saved)
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        cases = [
            (('--profile', 'unknown'), 'invalid choice', 2),
            (('--profile',), 'expected one argument', 2),
            (('--roles', 'unknown'), 'unknown or repeated specialist role', 1),
            (('--roles', 'bug-hunt,bug-hunt'), 'unknown or repeated specialist role', 1),
            (('--diff-budget', '0'), 'limits must be positive', 1),
            (('--diff-budget', '-1'), 'limits must be positive', 1),
            (('--timeout', 'inf'), 'limits must be positive', 1),
            (('--ja-timeout', 'inf'), 'limits must be positive', 1),
            (('--timeout', 'nan'), 'limits must be positive', 1),
            (('--timeout', '0'), 'limits must be positive', 1),
            (('--timeout', '-1'), 'limits must be positive', 1),
            (('--ja-timeout', '0'), 'limits must be positive', 1),
            (('--ja-timeout', '-1'), 'limits must be positive', 1),
            (('--roles', 'security,bug-hunt,architecture,performance,test-quality'), 'too many specialist roles', 1),
            (('--only', 'ja-review'), 'all reviewers excluded', 1),
            (('--exclude', 'claude', '--exclude', 'codex', '--exclude', 'agy', '--exclude', 'ja-review'), 'all reviewers excluded', 1)]
        for options, reason, code in cases:
            with self.subTest(options=options):
                target = self.root / ('invalid-' + str(len(list(self.root.glob('invalid-*')))))
                self.call('init', target, '--cwd', self.repo, *options, code=code)
                self.assertIn(reason, self.last_stderr)
                self.assertFalse((target / 'run.json').exists())
                self.assertFalse((target / 'findings.json').exists())
        optional = ['security', 'bug-hunt', 'architecture', 'performance']
        for roles in (optional, [*mr.DEFAULT_SPECIALISTS, *optional]):
            with self.subTest(roles=roles):
                target = self.root / ('valid-' + str(len(roles)))
                run = self.call('init', target, '--cwd', self.repo, '--roles', ','.join(roles))
                self.assertEqual(run['roles'], roles)
        self.assertEqual(len(optional), mr.MAX_OPTIONAL_SPECIALISTS)
        self.assertEqual(len(optional) + len(mr.DEFAULT_SPECIALISTS), mr.MAX_SPECIALISTS)
        outside = self.root / 'outside'
        outside.mkdir()
        self.call('init', self.root / 'run-outside', '--cwd', self.repo, '--path', outside, code=1)
        self.assertEqual(self.last_stderr.strip(), 'target spans multiple roots')
        nested = self.repo / 'nested'
        nested.mkdir()
        self.git('init', str(nested))
        self.call('init', self.root / 'run-nested', '--cwd', self.repo, '--path', nested, code=1)
        self.assertEqual(self.last_stderr.strip(), 'target spans multiple repositories')
        self.call('init', self.repo / 'bad-run', '--cwd', self.repo, code=1)
        self.assertIn('review directory must be outside target', self.last_stderr)
        self.assertFalse((self.repo / 'bad-run').exists())
        for cwd in (self.root / 'missing-cwd', self.repo / 'a.txt'):
            with self.subTest(cwd=cwd):
                before = (self.run / 'findings.json').read_bytes()
                self.call('init', self.root / 'invalid-cwd', '--cwd', cwd, code=1)
                self.assertIn('cwd must be a directory', self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), before)

    def test_prompts_all_cli_unavailable(self):
        self.changed_repository('--roles', '')
        (self.bin / 'claude').unlink()
        (self.bin / 'codex').unlink()
        self.call('prompts', self.iter, code=1)
        self.assertIn('no installed reviewer selected', self.last_stderr)
        self.assertFalse((self.iter / 'prompts.json').exists())

    def test_rereview_reconsider_and_previous_fix_summaries(self):
        self.changed_repository('--roles', '')
        self.add()
        self.add(problem='直した指摘')
        self.call('ledger', self.run, 'hold', 'F1', '--reason', '保留の理由')
        self.call('ledger', self.run, 'fix', 'F2', '--iteration', 1, '--summary', '検証した修正')
        second = self.run / 'iter-2'
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('保留の理由', text)
        self.assertIn('検討済みのため再報告不要', text)
        expected = (second / 'claude.prompt.md').read_bytes()
        self.call('prompts', second, '--reconsider', '')
        self.assertEqual((second / 'claude.prompt.md').read_bytes(), expected)
        self.call('prompts', second, '--reconsider', 'F1')
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertNotIn('保留の理由', text)
        self.assertIn('検証した修正', text)
        self.call('prompts', second, '--reconsider', 'F99', code=1)
        self.assertIn('unknown reconsider ID', self.last_stderr)

    def test_huge_diff_threshold_exact_boundary(self):
        self.changed_repository('--roles', '')
        self.call('prompts', self.iter)
        text = (self.iter / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertNotIn('target.diff', text)
        # Get the exact embedding size without reconstructing the implementation's diff.
        run = self.read_json(self.run / 'run.json')
        run['diffBudget'] = 1
        self.write_json(self.run / 'run.json', run)
        self.call('prompts', self.iter)
        size = (self.iter / 'target.diff').stat().st_size
        for budget, external in [(size, False), (size - 1, True)]:
            with self.subTest(budget=budget):
                run['diffBudget'] = budget
                self.write_json(self.run / 'run.json', run)
                self.call('prompts', self.iter)
                self.assertEqual('差分全文を必ず読む:' in (self.iter / 'claude.prompt.md').read_text(encoding='utf-8'), external)

    def test_ja_batches_large_file_preserve_numbers_and_limits(self):
        self.repository()
        (self.repo / 'ja.txt').write_text(('日本語' * 50 + '\n') * 1000)
        self.ja_initialize()
        self.call('prompts', self.iter)
        jobs = [j for j in self.read_json(self.iter / 'prompts.json')['reviewers'] if j['source'] == 'ja-review']
        self.assertGreater(len(jobs), 1)
        texts = [Path(j['prompt']).read_text(encoding='utf-8') for j in jobs]
        self.assertTrue(all(Path(j['prompt']).stat().st_size <= mr.JA_BATCH_LIMIT for j in jobs))
        self.assertIn('1000: ', ''.join(texts))
        self.assertTrue(all(j['timeout'] == mr.JA_TIMEOUT for j in jobs))
        self.assertTrue(all('=== FILE: ja.txt' in text for text in texts))
        self.assertTrue(self.call('review', self.iter)['success'])
        result = self.call('collect', self.iter)
        self.assertEqual(result['findings'], [])
        self.assertEqual(result['absent'], [])

    def test_ja_single_oversized_line_errors_without_truncation(self):
        self.repository()
        (self.repo / 'ja.txt').write_text('語' * 40000)
        self.ja_initialize()
        self.call('prompts', self.iter, code=1)
        self.assertIn('single ja line exceeds batch limit', self.last_stderr)
        self.assertFalse((self.iter / 'prompts.json').exists())

    def test_ja_partial_batch_failure_and_native_format(self):
        self.repository()
        (self.repo / 'ja.txt').write_text(('日本語' * 50 + '\n') * 1000)
        self.ja_initialize()
        self.call('prompts', self.iter)
        parameters = {Path(job['prompt']).read_text(): job['model'] for job in
                      self.read_json(self.iter / 'prompts.json')['reviewers'] if job['source'] == 'ja-review'}
        self.fake_agy(ja='parameters=' + repr(parameters) + '\n' + """import sys
assert sys.argv[sys.argv.index('--mode')+1] == 'plan'
assert sys.argv[sys.argv.index('--model')+1] == parameters[sys.argv[sys.argv.index('-p')+1]]
assert sys.argv[sys.argv.index('--model')+1] == 'gemini-4-neon-medium'
if '1000: ' in sys.argv[-1]:
    for severity in ('high', 'medium', 'low'):
        print(f'### {severity} ja.txt:1000\\n- 分類: 冗長\\n- 原文: `原文`\\n- 修正案: `修正`\\n- 理由: 長い')
else:
    sys.exit(1)
""")
        self.call('review', self.iter)
        result = self.call('collect', self.iter)
        self.assertEqual(result['findings'][0]['source'], 'ja-review')
        self.assertEqual([f['severity'] for f in result['findings']], ['高', '中', '低'])
        self.assertNotIn('ja-review', result['absent'])
        self.assertTrue(result['failedBatches'])

    def test_review_nonzero_empty_malformed_and_partial_success(self):
        for body, reason in [("print('問題なし'); raise SystemExit(1)", 'exit 1'),
                             ('', 'no valid report'),
                             ("print('### 指摘1（重要度: 高）')", 'incomplete common report'),
                             ("print('### 指摘1（重要度: 最高）')", 'malformed report heading')]:
            with self.subTest(body=body):
                self.review_plan([self.job('claude', 'claude-general'), self.job('codex', 'codex-general')])
                self.fake('claude', body)
                self.call('review', self.iter)
                results = self.read_json(self.iter / 'review.json')['reviewers']
                self.assertEqual(results[0]['status'], 'absent')
                self.assertEqual(len(results[0]['attempts']), 2)
                self.assertEqual([a['reason'] for a in results[0]['attempts']], [reason] * mr.MAX_ATTEMPTS)
                self.assertEqual(results[1]['status'], 'success')

    def test_review_parallel_and_readonly_arguments_stdin_cwd(self):
        self.review_plan([self.job('claude', 'claude-general', 20), self.job('codex', 'codex-general', 20)])
        self.fake('claude', """import sys,time
from pathlib import Path
Path('claude-started').touch()
end=time.monotonic()+15
while not Path('codex-started').exists() and time.monotonic()<end: time.sleep(.01)
assert Path('codex-started').exists()
assert sys.stdin.read()=='review'
assert sys.argv[sys.argv.index('--tools')+1]=='Read,Glob,Grep'
print('問題なし')
""")
        self.fake('codex', """import sys,time
from pathlib import Path
Path('codex-started').touch()
end=time.monotonic()+15
while not Path('claude-started').exists() and time.monotonic()<end: time.sleep(.01)
assert Path('claude-started').exists()
assert sys.stdin.read()=='review'
assert sys.argv[sys.argv.index('-s')+1]=='read-only'
assert '--skip-git-repo-check' in sys.argv
Path(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')
""")
        self.call('review', self.iter)
        self.assertTrue(all(j['status'] == 'success' for j in self.read_json(self.iter / 'review.json')['reviewers']))

    def test_timeout_kills_children_and_does_not_reuse_stale_output(self):
        self.review_plan([self.job('claude', 'claude-general', .1)])
        stale = self.iter / 'claude-general.md'
        stale.write_text('問題なし')
        child = """import os,time
from pathlib import Path
Path('started-'+str(os.getppid())).write_text(str(os.getpid()))
time.sleep(60)
Path('leaked').touch()
"""
        self.fake('claude', 'import subprocess,sys\n'
                  + 'child=subprocess.Popen([sys.executable,"-c",' + repr(child) + '])\nchild.wait()\n')
        result = self.review_after_start()
        self.assertEqual(result['reviewers'][0]['status'], 'absent')
        self.assertEqual(len(result['reviewers'][0]['attempts']), mr.MAX_ATTEMPTS)
        self.assertTrue(all(a['reason'] == 'timeout' for a in result['reviewers'][0]['attempts']))
        markers = list(self.repo.glob('started-*'))
        self.assertEqual(len(markers), 2)
        for marker in markers:
            with self.subTest(marker=marker.name):
                pid = marker.read_text(encoding='utf-8')
                self.assert_process_stopped(pid)
        self.assertFalse((self.repo / 'leaked').exists())
        self.assertFalse(stale.exists())

    def test_review_interruption_does_not_publish_completion(self):
        self.review_plan([self.job('claude', 'claude-general', 5)])
        self.fake('claude', "from pathlib import Path\nimport os,time\nPath('started').write_text(str(os.getpid()))\ntime.sleep(5)\n")
        process = subprocess.Popen([sys.executable, str(CLI), 'review', str(self.iter)],
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            end = time.monotonic() + 3
            while not (self.repo / 'started').exists() and time.monotonic() < end:
                time.sleep(.01)
            self.assertTrue((self.repo / 'started').exists())
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=3)
            self.assertEqual(process.returncode, 1)
            self.assertFalse((self.iter / 'review.json').exists())
            pid = (self.repo / 'started').read_text()
            self.assert_process_stopped(pid)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_collect_plus_minus_five_six_context_and_deletion_boundary(self):
        patch = '--- a/a.py\n+++ b/a.py\n@@ -7,7 +7,7 @@\n c\n c\n c\n-old\n+new\n c\n c\n c\n'
        for line, near in [(4, False), (5, True), (15, True), (16, False)]:
            with self.subTest(line=line):
                result = self.collection_fixture(self.report(line), patch)
                self.assertIs(result['findings'][0]['nearPreviousFix'], near)
                text = (self.run / 'iter-2/collected.md').read_text()
                self.assertIn('[近傍]' if near else '[近傍外]', text)
        deletion = '--- a/a.py\n+++ b/a.py\n@@ -8,2 +8,0 @@\n-old\n-old2\n'
        self.assertTrue(self.collection_fixture(self.report(13), deletion)['findings'][0]['nearPreviousFix'])
        self.assertFalse(self.collection_fixture(self.report(14), deletion)['findings'][0]['nearPreviousFix'])

    def test_collect_unknown_binary_unknown_line_sorting_and_duplicates(self):
        text = self.report('-', path='z.py') + self.report(2, path='z.py') + self.report(1, path='a.py')
        patch = 'diff --git a/a.py b/a.py\nBinary files a/a.py and b/a.py differ\n'
        result = self.collection_fixture(text, patch)
        self.assertEqual([f['line'] for f in result['findings']], [1, 2, None])
        self.assertIsNone(result['findings'][0]['nearPreviousFix'])
        self.assertIsNone(result['findings'][2]['nearPreviousFix'])
        self.assertIs(result['findings'][1]['nearPreviousFix'], False)
        result = self.collection_fixture(self.report(2) * 2, '')
        self.assertEqual(len(result['findings']), 2)

    def test_collect_first_line_multiple_hunks_and_multiple_locations(self):
        patch = '--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+first\n@@ -30 +31 @@\n-old\n+new\n'
        text = self.report(20).replace('a.py:20', 'a.py:20（他: a.py:36, a.py:100）')
        result = self.collection_fixture(text, patch)['findings'][0]
        self.assertEqual([p['nearPreviousFix'] for p in result['locations']], [False, True, False])
        self.assertTrue(result['nearPreviousFix'])
        for separator in (',', '、'):
            with self.subTest(separator=separator):
                text = self.report(20).replace('a.py:20', 'a.py:20（他: a.py:36' + separator + 'a.py:100）')
                parsed = self.collection_fixture(text, patch)['findings'][0]
                self.assertEqual([p['line'] for p in parsed['locations']], [20, 36, 100])
        text = self.report(20).replace('a.py:20', 'a.py:20（他: "a,b.py":3、"a、b.py":4）')
        parsed = self.collection_fixture(text, patch)['findings'][0]
        self.assertEqual([p['file'] for p in parsed['locations']], ['a.py', 'a,b.py', 'a、b.py'])
        text = self.report('-').replace('a.py:-', 'a.py:-（他: a.py:100）')
        result = self.collection_fixture(text, patch)['findings'][0]
        self.assertEqual([p['nearPreviousFix'] for p in result['locations']], [None, False])
        self.assertIsNone(result['nearPreviousFix'])
        self.assertIn('[判定不能]', (self.run / 'iter-2/collected.md').read_text())
        self.assertTrue(self.collection_fixture(self.report(6), patch)['findings'][0]['nearPreviousFix'])

    def test_collect_preserves_mixed_report_and_refuses_unfinished_review(self):
        self.collection_fixture('問題なし')
        self.fake('claude', 'print(' + repr(self.report(2) + '\n### 指摘2（重要度: 高）\n- 問題: 欠落\n') + ')')
        self.call('review', self.run / 'iter-2')
        result = self.call('collect', self.run / 'iter-2')
        self.assertEqual(len(result['findings']), 2)
        self.assertIn('parseError', result['findings'][0])
        (self.run / 'iter-2' / 'review.json').unlink()
        self.call('collect', self.run / 'iter-2', code=1)
        self.assertIn('review.json', self.last_stderr)

    def test_collect_crlf_preface_and_unknown_report_line(self):
        result = self.collection_fixture(('前置き\n' + self.report('-', path='日本語.txt')).replace('\n', '\r\n'))
        self.assertIsNone(result['findings'][0]['line'])
        self.assertIn('日本語.txt:-', (self.run / 'iter-2' / 'collected.md').read_text(encoding='utf-8'))

    def test_canonical_format_and_roles_missing_fail_closed(self):
        isolated = self.root / 'skill'
        shutil.copytree(CLI.parent.parent, isolated,
                        ignore=shutil.ignore_patterns('.git', '__pycache__'))
        self.changed_repository('--roles', '')
        for filename, reason in [('references/roles.md', 'invalid role catalog'),
                                 ('SKILL.md', 'common report heading missing')]:
            with self.subTest(filename=filename):
                path = isolated / filename
                original = path.read_text(encoding='utf-8')
                path.write_text('no matching headings')
                try:
                    result = subprocess.run([sys.executable, str(isolated / 'scripts/mr.py'),
                                             'prompts', str(self.iter)], env=self.env, capture_output=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(reason.encode(), result.stderr)
                    self.assertFalse((self.iter / 'prompts.json').exists())
                finally:
                    path.write_text(original)
        path = isolated / 'references/roles.md'
        original = path.read_text()
        for slug, code in [('extra', 0), ('general', 1)]:
            with self.subTest(slug=slug):
                path.write_text(original + f'\n## 14. 追加（role-{slug}.md）\n追加の視点\n')
                try:
                    result = subprocess.run([sys.executable, str(isolated / 'scripts/mr.py'),
                                             'prompts', str(self.iter)], env=self.env, capture_output=True)
                    self.assertEqual(result.returncode, code, result.stderr)
                    if code:
                        self.assertIn(b'invalid role catalog', result.stderr)
                finally:
                    path.write_text(original)

    def test_rules_missing_guard_copy_and_exit_codes(self):
        self.ready_diff()
        self.assertEqual(self.call('rules', self.iter)['reason'], 'jev-guard not installed')
        task = self.root / 'task'
        task.write_text('fix')
        self.call('task', self.iter, '--input', task)
        self.call('fixdiff', self.iter)
        for code, status in [(0, 'clear'), (10, 'candidates'), (1, 'error'), (2, 'error')]:
            with self.subTest(code=code):
                self.fake('jev-guard', f"import sys\nprint('output')\nprint('err',file=sys.stderr)\nsys.exit({code})\n")
                result = self.call('rules', self.iter, code=10 if code == 10 else 0)
                self.assertEqual(result['status'], status)
                self.assertEqual(result['stdout'], 'output\n')
                self.assertEqual(result['stderr'], 'err\n')
        valid = (self.iter / 'task.json').read_bytes()
        for entry in ([], {'sequence': 1}):
            with self.subTest(entry=entry):
                try:
                    self.write_json(self.iter / 'task.json', entry)
                    self.assertEqual(self.call('rules', self.iter)['reason'], 'invalid delegation task')
                finally:
                    (self.iter / 'task.json').write_bytes(valid)
        (self.iter / 'snapshot.mode').write_text('copy')
        state = self.read_json(self.iter / 'fixdiff.json')
        state['mode'] = 'copy'
        state['state'] = {'files': {}, 'diffHash': state['diffHash']}
        self.write_json(self.iter / 'fixdiff.json', state)
        self.assertEqual(self.call('rules', self.iter)['reason'], 'copy mode')

    def test_rules_task_number_mismatch_and_new_delegation(self):
        self.ready_diff()
        task = self.root / 'task'
        task.write_text('first')
        self.call('task', self.iter, '--input', task)
        task.write_text('second')
        self.call('task', self.iter, '--input', task)
        self.assertFalse((self.iter / 'fixdiff.json').exists())
        self.assertEqual(self.call('gate', self.iter)['next'], 'abort')
        self.assertEqual(self.call('rules', self.iter)['status'], 'not_performed')
        self.call('fixdiff', self.iter)
        self.fake('jev-guard', "print('clear')")
        entry = self.read_json(self.iter / 'task.json')
        self.assertEqual(entry['sequence'], 2)
        entry['sequence'] = 1
        self.write_json(self.iter / 'task.json', entry)
        self.assertEqual(self.call('rules', self.iter)['reason'], 'stale delegation task')

    def test_copy_diff_mode_change_then_content_change_stats_and_proximity(self):
        first, second = self.repo / 'a.py', self.repo / 'z.py'
        for path in (first, second):
            path.write_text('before\n')
            path.chmod(0o644)
        self.call('snapshot', self.iter)
        first.chmod(0o755)
        for path in (first, second):
            path.write_text('after\n')
        result = self.call('fixdiff', self.iter)
        self.assertEqual(result['mode'], 'copy')
        patch = (self.iter / 'fix.diff').read_text()
        self.assertEqual(patch.count('diff --git '), 1)
        self.assertIn('old mode 100644\nnew mode 100755', patch)
        self.assertLess(patch.index('+after'), patch.index('--- a/z.py'))
        self.assertIn('statsPath', self.stats_gate())
        self.assertEqual(self.stats_rows()[-1]['fixDiff'],
                         {'additions': 2, 'deletions': 2, 'empty': False})
        findings = self.collection_fixture(self.report(1, path='z.py'))['findings']
        self.assertIs(findings[0]['nearPreviousFix'], True)

    def test_copy_diff_detects_executable_bit_without_content_change(self):
        path = self.repo / 'script'
        path.write_text('echo test\n')
        path.chmod(0o644)
        self.initialize('--path', 'script')
        self.call('snapshot', self.iter)
        self.assertTrue(self.call('fixdiff', self.iter)['empty'])
        path.chmod(0o755)
        result = self.call('fixdiff', self.iter)
        self.assertFalse(result['empty'])
        self.assertTrue(result['changed'])
        self.assertIn('old mode 100644\nnew mode 100755', (self.iter / 'fix.diff').read_text())
        self.assertFalse(self.call('fixdiff', self.iter)['changed'])
        path.chmod(0o644)
        result = self.call('fixdiff', self.iter, '--after-check')
        self.assertTrue(result['changed'])
        self.assertTrue(result['empty'])

    def test_invalid_run_prompts_and_review_states_are_diagnosed(self):
        self.review_plan()
        self.call('review', self.iter)
        for path, command in [(self.run / 'run.json', ('task', self.iter, '--input', self.root / 'task')),
                              (self.iter / 'prompts.json', ('review', self.iter)),
                              (self.iter / 'review.json', ('collect', self.iter))]:
            valid = self.read_json(path)
            cases = [[], {}]
            cases.extend({key: value for key, value in valid.items() if key != missing}
                         for missing in (('tasks', 'baseSummary', 'taskSequence') if path.name == 'run.json'
                                         else ('reviewers',)))
            if path.name == 'run.json':
                cases.extend(dict(valid, **{key: []}) for key in ('tasks', 'baseSummary', 'profile'))
                cases.append(dict(valid, tasks={'iter-1': []}))
            else:
                cases.extend([dict(valid, reviewers={}), dict(valid, reviewers=[{}]),
                              dict(valid, reviewers=[[]])])
                for key in ('cli', 'source', 'output', 'timeout'):
                    job = dict(valid['reviewers'][0])
                    del job[key]
                    cases.append(dict(valid, reviewers=[job]))
                if path.name == 'review.json':
                    cases.append(dict(valid, reviewers=[dict(valid['reviewers'][0], cli='unknown')]))
            for state in cases:
                with self.subTest(path=path.name, state=state):
                    try:
                        self.write_json(path, state)
                        self.call(*command, code=1)
                        self.assertIn('invalid ' + ('run state' if path.name == 'run.json' else path.name), self.last_stderr)
                    finally:
                        self.write_json(path, valid)

    def test_review_stops_children_after_leader_exits_successfully(self):
        self.review_plan([self.job('claude', 'claude-general')])
        self.fake('claude', "import subprocess,sys\nfrom pathlib import Path\n"
                  "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
                  "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                  "Path('child').write_text(str(child.pid))\nprint('問題なし')\n")
        result = self.call('review', self.iter)
        self.assertEqual(result['reviewers'][0]['status'], 'success')
        self.assert_process_stopped((self.repo / 'child').read_text())

    def test_gate_schema_type_matrix_and_no_automatic_overrule(self):
        self.ready_diff()
        for changes, reason in [
                ({'verdict': 'other'}, 'invalid gate verdict or ID'),
                ({'verdictId': ''}, 'invalid gate verdict or ID'),
                ({'findings': {}}, 'invalid gate arrays or newRisk'),
                ({'newRisk': []}, 'invalid gate arrays or newRisk'),
                ({'sections': {}}, 'invalid gate arrays or newRisk'),
                ({'reason': None}, 'missing gate reason'),
                ({'findings': [{'id': 'F1', 'resolved': 'true'}]}, 'invalid finding verdict'),
                ({'findings': [{'resolved': True}]}, 'invalid finding verdict'),
                ({'findings': [{'id': 'F1'}]}, 'invalid finding verdict'),
                ({'newRisk': {'value': 1}}, 'invalid newRisk'),
                ({'newRisk': {}}, 'invalid newRisk'),
                ({'findings': [{'id': 'F1', 'resolved': True, 'rationale': 1}]}, 'invalid finding rationale'),
                ({'newRisk': {'value': False, 'rationale': 1}}, 'invalid newRisk rationale'),
                ({'sections': [{}]}, 'invalid section'),
                ({'sections': [{'path': ''}]}, 'invalid section'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': None}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': 'F1'}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': [['F1']]}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': [{}]}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': ['']}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': [1]}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': [' ']}]}, 'invalid section findingIds'),
                ({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': [False]}]}, 'invalid section findingIds'),
                *[({'reason': 'low_confidence', 'sections': [{'path': 'a', 'findingIds': ['F1'], 'ownedFindingIds': value}]},
                   'invalid section ownedFindingIds') for value in (None, 'F1', [['F1']], [{}], [''], [1], [' '], [False])],
                # jev-guard は入力した指摘をすべて findings[] に載せるので、未対応の ID は必ずそこにあり重複しない。
                *[({'unmatchedFindings': value}, 'invalid unmatchedFindings')
                  for value in (['FAKE'], ['F1', 'FAKE'], ['F1', 'F1'])],
                *[({'unmatchedFindings': value}, 'invalid unmatchedFindings')
                  for value in (None, 'F1', [['F1']], [{}], [''], [1], [' '], [False])],
                ({'sections': [{'path': 'a', 'error': 1}]}, 'invalid section error'),
                ({'sections': [{'path': 'a', 'newRiskRationale': 1}]}, 'invalid section rationale'),
                ({'sections': [{'path': 'a', 'newRiskProbability': True}]}, 'invalid section risk probability'),
                ({'sections': [{'path': 'a', 'newRiskProbability': 1.1}]}, 'invalid section risk probability'),
                ({'verdict': 'skippable', 'reviewPrompt': 1}, 'missing gate reviewPrompt')]:
            with self.subTest(changes=changes):
                self.fake_gate(self.verdict(**changes))
                result = self.call('gate', self.iter)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['next'], 'rereview')
                self.assertEqual(result, self.read_json(self.iter / 'gate.json'))
        for changes in [{'findings': [{'id': 'F1', 'resolved': None}]},
                        {'sections': [{'path': 'a', 'error': ''}]},
                        {'reason': 'no_fixed_findings'}]:
            with self.subTest(changes=changes):
                self.fake_gate(self.verdict(**changes))
                result = self.call('gate', self.iter)
                self.assertFalse(result['overruleEligible'])
                self.assertEqual(result['next'], 'caller_decision')
                self.assertEqual([g['kind'] for g in result['grounds']],
                                 ['newRisk'] if 'sections' in changes else ['newRisk', 'section'])
        self.fake_gate(self.verdict(newRisk={'value': None}, findings=[{'id': 'F1', 'resolved': None}]))
        result = self.call('gate', self.iter)
        self.assertEqual([g['kind'] for g in result['grounds']], ['section'])
        self.fake_gate(self.verdict(verdict='skippable', reviewPrompt='確認する'))
        self.assertFalse(self.call('gate', self.iter)['overruleEligible'])

    def test_gate_missing_fields_bad_json_nonzero_and_missing_guard(self):
        self.ready_diff()
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'jev-guard not installed')
        self.assertEqual(result['next'], 'rereview')
        for key in ['verdict', 'verdictId', 'findings', 'newRisk', 'sections', 'reason']:
            with self.subTest(key=key):
                value = self.verdict()
                del value[key]
                self.fake_gate(value)
                reason = 'invalid gate verdict or ID' if key in ('verdict', 'verdictId') else \
                    'missing gate reason' if key == 'reason' else 'invalid gate arrays or newRisk'
                result = self.call('gate', self.iter)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['next'], 'rereview')
        self.fake('jev-guard', "print('{bad json')")
        result = self.call('gate', self.iter)
        self.assertIn('Expecting property name', result['reason'])
        self.assertEqual(result['next'], 'rereview')
        self.fake('jev-guard', "import sys\nprint('output')\nprint('err', file=sys.stderr)\nsys.exit(1)")
        result = self.call('gate', self.iter)
        self.assertEqual(result['exitCode'], 1)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['next'], 'rereview')
        self.assertEqual(result['stdout'], 'output\n')
        self.assertEqual(result['stderr'], 'err\n')

        self.fake('jev-guard', "import sys\nsys.stdout.buffer.write(b'\\xff')")
        result = self.call('gate', self.iter)
        self.assertEqual(result['status'], 'not_performed')
        self.assertEqual(result['next'], 'rereview')

    def test_gate_empty_tree_copy_limit_order_and_incomplete_ledger(self):
        self.repository()
        self.call('snapshot', self.iter)
        self.call('fixdiff', self.iter)
        self.assertEqual(self.call('gate', self.iter)['next'], 'finish')
        self.assertEqual(self.call('rules', self.iter)['reason'], 'empty fix diff')
        (self.repo / 'a.txt').write_text('fix\n')
        self.call('fixdiff', self.iter)
        self.fake_render_guard()
        self.add()
        ledger = self.read_json(self.run / 'findings.json')
        ledger['findings'][0]['status'] = 'fixed'
        self.write_json(self.run / 'findings.json', ledger)
        result = self.call('gate', self.iter)
        self.assertEqual(result['reason'], 'fixed finding needs summary and iteration')
        self.assertEqual(result['next'], 'rereview')
        ledger['iteration'] = mr.MAX_ITERATIONS
        ledger['findings'] = []
        self.write_json(self.run / 'findings.json', ledger)
        self.assertEqual(self.call('gate', self.iter)['next'], 'limit')
        ledger['iteration'] = mr.MAX_ITERATIONS - 1
        self.write_json(self.run / 'findings.json', ledger)
        self.fake_gate(self.verdict())
        self.assertEqual(self.call('gate', self.iter)['next'], 'caller_decision')

    def test_gate_recheck_and_all_grounds_preserved(self):
        self.ready_diff()
        self.fake_gate(self.verdict(findings=[{'id': 'F1', 'resolved': False, 'rationale': 'not fixed'}],
                                    rechecks=[{'findingIds': ['F1'], 'paths': ['a.txt'], 'mode': 'full'},
                                              {'findingIds': ['F2'], 'paths': ['b.txt'], 'mode': 'full'}]))
        result = self.call('gate', self.iter)
        self.assertEqual(len(result['grounds']), 3)
        self.assertEqual([g['kind'] for g in result['grounds']], ['finding', 'newRisk', 'section'])
        self.assertEqual(result['grounds'][0]['rechecks'][0]['findingIds'], ['F1'])
        self.assertEqual(len(result['grounds'][0]['rechecks']), 1)
        self.assertTrue(result['overruleEligible'])

    def test_same_finding_reported_again_after_previous_fix_gets_new_id(self):
        self.add()
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'fix')
        ledger = self.read_json(self.run / 'findings.json')
        ledger['iteration'] = 2
        self.write_json(self.run / 'findings.json', ledger)
        self.assertEqual(self.add()['ids'], ['F2'])
        self.assertEqual(self.add()['ids'], ['F2'])

    def test_new_ledger_entries_require_status_dependent_fields(self):
        original = (self.run / 'findings.json').read_bytes()
        for changes, reason in [({'status': 'rejected'}, 'rejection/hold reason required'),
                                ({'status': 'on_hold', 'reason': ''}, 'rejection/hold reason required'),
                                ({'status': 'fixed'}, 'fixed finding needs summary and iteration'),
                                ({'status': 'fixed', 'fixSummary': 'x'}, 'fixed finding needs summary and iteration'),
                                ({'status': 'unresolved', 'reason': 'not permitted'}, 'reason is only for rejected/on_hold')]:
            with self.subTest(changes=changes):
                source = self.root / 'bad-entry.json'
                self.write_json(source, self.finding(**changes))
                self.call('ledger', self.run, 'add', '--input', source, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_staged_unstaged_renamed_deleted_files_and_empty_tree_id(self):
        self.repository()
        (self.repo / 'delete.txt').write_text('delete\n')
        self.git('add', '.')
        self.git('commit', '-m', 'more')
        self.git('mv', 'a.txt', 'renamed.txt')
        (self.repo / 'renamed.txt').write_text('staged\n')
        self.git('add', 'renamed.txt')
        (self.repo / 'renamed.txt').write_text('unstaged\n')
        (self.repo / 'delete.txt').unlink()
        self.call('snapshot', self.iter)
        tree = (self.iter / 'snapshot.tree').read_text(encoding='utf-8').strip()
        self.assertEqual(self.git('cat-file', '-p', tree + ':renamed.txt'), b'unstaged\n')
        self.assertNotIn(b'delete.txt', self.git('ls-tree', '-r', tree))
        (self.iter / 'snapshot.tree').write_text('')
        self.call('fixdiff', self.iter, code=1)
        self.assertIn('invalid snapshot tree', self.last_stderr)
        self.assertFalse((self.iter / 'fixdiff.json').exists())

    def test_copy_path_traversal_and_snapshot_output_collision(self):
        self.repository()
        ledger = self.read_json(self.run / 'findings.json')
        ledger['findings'] = [dict(self.finding(file='../outside',
            problem='不備（他: /absolute:1, a.txt:2, missing-line）'), id='F1', status='unresolved')]
        self.write_json(self.run / 'findings.json', ledger)
        self.use_copy_mode(['a.txt'])
        self.call('snapshot', self.iter)
        excluded = self.read_json(self.iter / 'snapshot.json')['excluded']
        self.assertEqual(len(excluded), 3)
        self.assertEqual(sorted(reason.split(':', 1)[0] for reason in excluded),
                         ['invalid location', 'unsafe relative file', 'unsafe relative file'])
        self.assertEqual((self.iter / 'snapshot.files').read_bytes(), b'a.txt\0')
        self.write_json(self.run / 'findings.json', dict(ledger, findings=[]))
        second = self.run / 'iter-2'
        second.mkdir()
        (second / 'snapshot.files').mkdir()
        self.call('snapshot', second, code=1)
        self.assertIn('snapshot.files', self.last_stderr)
        self.assertFalse((second / 'snapshot.mode').exists())

    def test_copy_outside_new_file_is_not_compared_or_gated(self):
        self.repository()
        self.use_copy_mode(['a.txt'])
        self.call('snapshot', self.iter)
        (self.repo / 'outside.txt').write_text('outside\n')
        self.call('fixdiff', self.iter)
        self.assertNotIn('outside.txt', (self.iter / 'fix.diff').read_text(encoding='utf-8'))
        self.assertEqual(self.call('gate', self.iter)['reason'], 'copy mode')
        self.assertEqual(self.call('rules', self.iter)['reason'], 'copy mode')

    def test_collect_git_c_quoted_octal_path(self):
        # A real git patch supplies the path spelling; do not mirror an escaping implementation.
        self.repository()
        name = '日本語\t".txt'
        (self.repo / name).write_text('before\n')
        self.git('add', '.')
        self.git('commit', '-m', 'path')
        (self.repo / name).write_text('after\n')
        patch = self.git('diff').decode()
        result = self.collection_fixture(self.report(1, path=name), patch)
        self.assertTrue(result['findings'][0]['nearPreviousFix'])

    def test_copy_diff_quotes_tabs_and_newlines_for_proximity(self):
        self.repository()
        names = ['tab\tname.txt', 'line\nbreak.txt']
        binary = 'binary and b/part'
        (self.repo / 'binary and b').mkdir()
        (self.repo / binary).write_bytes(b'a\0b')
        for name in names:
            (self.repo / name).write_text('before\n')
        self.use_copy_mode([*names, binary])
        self.call('snapshot', self.iter)
        for name in names:
            (self.repo / name).write_text('after\n')
        (self.repo / binary).write_bytes(b'c\0d')
        self.call('fixdiff', self.iter)
        patch = (self.iter / 'fix.diff').read_text()
        result = self.collection_fixture(''.join(self.report(1, path=json.dumps(name)) for name in [*names, binary]), patch)
        self.assertEqual({f['file'] for f in result['findings']}, {*names, binary})
        for finding in result['findings']:
            self.assertIs(finding['nearPreviousFix'], None if finding['file'] == binary else True)

    def test_unrepresentable_multiline_report_path_is_explicit_failure(self):
        self.collection_fixture('問題なし')
        self.replace_review_output(self.run / 'iter-2', self.report(1, path='line\nbreak.txt'))
        self.call('collect', self.run / 'iter-2', code=1)
        self.assertIn('invalid location', self.last_stderr)

    def test_ja_omits_binary_generated_lock_and_handles_changed_line_ranges(self):
        self.repository()
        for name in ('ja.txt', 'pnpm-lock.yaml', 'binary', 'dist/generated.txt'):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes('本文\n'.encode() + (b'\0' if name == 'binary' else b''))
        self.git('add', '.')
        self.git('commit', '-m', 'ja baseline')
        for name in ('ja.txt', 'pnpm-lock.yaml', 'binary', 'dist/generated.txt'):
            path = self.repo / name
            path.write_bytes('改稿\n'.encode() + (b'\0' if name == 'binary' else b''))
        self.ja_initialize()
        self.call('prompts', self.iter)
        text = (self.iter / 'ja-review/batch-1.txt').read_text(encoding='utf-8')
        self.assertIn('=== 指摘対象の行: 1-1', text)
        self.assertNotIn('pnpm-lock.yaml', text)
        self.assertNotIn('generated.txt', text)
        self.assertNotIn('=== FILE: binary', text)

    def test_render_external_error_is_reported_after_durable_ledger_update(self):
        self.fake('jev-guard', "import sys\nprint('render failure', file=sys.stderr)\nsys.exit(1)")
        source = self.root / 'input.json'
        self.write_json(source, self.finding())
        self.call('ledger', self.run, 'add', '--input', source, code=1)
        self.assertIn('render failure', self.last_stderr)
        self.assertEqual(len(self.read_json(self.run / 'findings.json')['findings']), 1)
        (self.bin / 'jev-guard').unlink()
        self.call('ledger', self.run, 'render')
        self.assertIn('不備', (self.run / 'ledger.md').read_text(encoding='utf-8'))

    def test_ledger_empty_input_and_top_level_schema(self):
        source = self.root / 'empty.json'
        self.write_json(source, [])
        self.assertEqual(self.call('ledger', self.run, 'add', '--input', source)['ids'], [])
        valid = self.read_json(self.run / 'findings.json')
        for value in [[], dict(valid, iteration=True), dict(valid, iteration=0),
                      dict(valid, findings={}), dict(valid, extra=1), dict(valid, reviewId='')]:
            with self.subTest(value=value):
                self.write_json(self.run / 'findings.json', value)
                self.call('ledger', self.run, 'render', code=1)
                reason = 'invalid ledger fields' if isinstance(value, list) or 'extra' in value else \
                    'findings must be an array' if isinstance(value['findings'], dict) else 'invalid ledger identity'
                self.assertIn(reason, self.last_stderr)
        self.write_json(self.run / 'findings.json', valid)
        source.write_text('')
        self.call('ledger', self.run, 'add', '--input', source, code=1)
        self.assertIn('Expecting value', self.last_stderr)

    def test_snapshot_mode_record_failure_and_read_failure(self):
        self.repository()
        self.fail_replacement(self.iter / 'snapshot.mode', 'snapshot', self.iter)
        self.assertTrue((self.iter / 'snapshot.tree').is_file())
        self.assertFalse((self.iter / 'snapshot.json').exists())
        self.assertFalse((self.iter / 'snapshot').exists())
        self.assertFalse((self.iter / 'snapshot.mode').exists())
        self.call('snapshot', self.iter)
        (self.iter / 'snapshot.mode').unlink()
        (self.iter / 'snapshot.mode').mkdir()
        self.call('fixdiff', self.iter, code=1)
        self.assertIn('Is a directory', self.last_stderr)

    def test_missing_specialist_cli_is_not_scheduled(self):
        self.changed_repository('--roles', 'bug-hunt')
        (self.bin / 'claude').unlink()
        self.call('prompts', self.iter)
        self.assertEqual([j['source'] for j in self.read_json(self.iter / 'prompts.json')['reviewers']],
                         ['claude-general', 'codex-general'])

    def test_unreadable_task_and_compare_output_save_failure(self):
        self.ready_diff()
        body = self.root / 'body'
        body.write_text('fix')
        self.call('task', self.iter, '--input', body)
        self.call('fixdiff', self.iter)
        (self.iter / 'fix-task.md').unlink()
        (self.iter / 'fix-task.md').mkdir()
        self.fake('jev-guard', "print('clear')")
        result = self.call('rules', self.iter)
        self.assertEqual(result['status'], 'not_performed')
        self.assertIn('Is a directory', result['reason'])
        (self.iter / 'fix.diff').unlink()
        (self.iter / 'fix.diff').mkdir()
        self.call('fixdiff', self.iter, '--after-check', code=1)
        self.assertIn('Is a directory', self.last_stderr)
        self.assertFalse((self.iter / 'fixdiff.json').exists())

    def test_rereview_exclusion_survives_and_ja_requires_explicit_decision(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n')
        self.initialize('--exclude', 'codex', '--roles', '', '--ja-skill', self.ja_skill())
        self.call('prompts', self.iter)
        self.assertEqual([j['source'] for j in self.read_json(self.iter / 'prompts.json')['reviewers']], ['claude-general', 'agy-general'])
        second = self.run / 'iter-2'
        self.call('prompts', second, '--ja-review')
        self.assertEqual([j['source'] for j in self.read_json(second / 'prompts.json')['reviewers']], ['claude-general', 'agy-general', 'ja-review'])
        self.assertFalse(self.read_json(self.run / 'run.json')['jaReview'])
        self.call('prompts', self.run / 'iter-3')
        self.assertEqual([j['source'] for j in self.read_json(self.run / 'iter-3/prompts.json')['reviewers']], ['claude-general', 'agy-general'])

    def test_ja_review_runs_by_default_only_in_first_iteration(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n')
        self.ja_initialize()

        def sources(directory, *options):
            return [j['source'] for j in self.call('prompts', directory, *options)['reviewers']]
        second, third = self.run / 'iter-2', self.run / 'iter-3'
        self.assertNotIn('ja-review', sources(self.iter, '--no-ja-review'))
        self.assertIn('ja-review', sources(self.iter))
        # 2回目以降は、省略時に init の設定があっても起動しない。
        self.assertNotIn('ja-review', sources(second))
        self.assertFalse((second / 'ja-review').exists())
        # 同じイテレーションでも明示して作り直せば、そのイテレーションだけ起動する。
        self.assertIn('ja-review', sources(second, '--ja-review'))
        self.assertTrue((second / 'ja-review').is_dir())
        # 明示の指定は次の呼び出しに残らず、省略時の作り直しで前回の ja-review の成果物も残さない。
        self.assertNotIn('ja-review', sources(second))
        self.assertFalse((second / 'ja-review').exists())
        self.assertIn('ja-review', sources(second, '--ja-review'))
        self.assertNotIn('ja-review', sources(second, '--no-ja-review'))
        self.assertFalse((second / 'ja-review').exists())
        self.assertNotIn('ja-review', sources(second, '--confirm'))
        self.assertNotIn('ja-review', sources(third))
        self.assertTrue(self.read_json(self.run / 'run.json')['jaReview'])

    def test_ja_review_skipped_by_default_in_later_iterations_except_ja_only_run(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n')
        self.ja_initialize()

        def sources(directory, *options):
            return [j['source'] for j in self.call('prompts', directory, *options)['reviewers']]
        self.assertIn('ja-review', sources(self.iter))
        # 確認回を挟まない通常回でも、日本語の変更があるまま 2回目以降は省略時に起動しない。
        (self.repo / 'a.txt').write_text('日本語の修正\n')
        self.assertNotIn('ja-review', sources(self.run / 'iter-2'))
        self.assertNotIn('ja-review', sources(self.run / 'iter-3'))
        skill = self.read_json(self.run / 'run.json')['jaSkill']
        self.assertTrue(self.read_json(self.run / 'run.json')['jaReview'])
        # ja-review だけを選んだ実行は、2回目以降も省略時に init の設定に従う。
        self.run = self.root / 'ja-only-run'
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', '--only', 'ja-review',
                  '--ja-review', '--ja-skill', skill)
        self.assertEqual(sources(self.run / 'iter-1'), ['ja-review'])
        self.assertEqual(sources(self.run / 'iter-2'), ['ja-review'])
        # 明示して外せばレビュアーがなくなり、台帳のイテレーションを進めずに止まる。
        self.call('prompts', self.run / 'iter-3', '--no-ja-review', code=1)
        self.assertIn('no reviewer selected', self.last_stderr)
        self.assertEqual(self.read_json(self.run / 'findings.json')['iteration'], 2)
        # 一方だけを除外した実行は、ほかのレビュアーが起動できるので 2回目以降は省略時に起動しない。
        self.run = self.root / 'one-excluded-run'
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', '--exclude', 'codex', '--roles', '',
                  '--ja-review', '--ja-skill', skill)
        self.assertEqual(sources(self.run / 'iter-1'), ['claude-general', 'agy-general', 'ja-review'])
        self.assertEqual(sources(self.run / 'iter-2'), ['claude-general', 'agy-general'])
        # agy の総合を除外し、claude・codex が未導入なら、2回目以降も init の校閲設定に従う。
        self.run = self.root / 'not-installed-run'
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', '--roles', '',
                  '--ja-review', '--ja-skill', skill, '--exclude', 'agy')
        (self.bin / 'claude').unlink()
        (self.bin / 'codex').unlink()
        _, carried = self.write_carried_pair()
        plan = self.call('prompts', self.run / 'iter-1')
        self.assertEqual([job['source'] for job in plan['reviewers']], ['claude-general', 'codex-general', 'ja-review'])
        self.assertNotRegex(Path(plan['reviewers'][-1]['prompt']).read_text(), r'(?m)^P[12] ')
        self.assertEqual(plan['carried'], {'from': carried['from'], 'rejected': 1, 'onHold': 1,
                                           'shown': 0, 'omitted': 2})
        self.assertIn('ja-review', sources(self.run / 'iter-2'))
        # agy の総合を選ぶ場合は、claude・codex が未導入でも 2 回目に校閲を起動しない。
        self.run = self.root / 'agy-installed-run'
        self.call('init', self.run, '--cwd', self.repo, '--path', '.', '--roles', '',
                  '--ja-review', '--ja-skill', skill)
        self.assertEqual(sources(self.run / 'iter-2'), ['claude-general', 'codex-general', 'agy-general'])
        result = self.call('review', self.run / 'iter-2')
        self.assertEqual(result['absent'], ['claude-general', 'codex-general'])
        self.assertEqual([j['source'] for j in result['reviewers'] if j['status'] == 'success'], ['agy-general'])

    def archive_dir(self, name='20260101-000000'):
        return Path(self.read_json(self.run / 'run.json')['cwd']) / '.multi-review' / name

    def exclude_multi_review(self):
        # Step 8 と同じく、.multi-review/ を git の無視対象にしてから写す。
        exclude = self.repo / '.git/info/exclude'
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open('a') as stream:
            stream.write('.multi-review/\n')

    def test_archive_copies_validated_state_and_carry_meta(self):
        self.repository()
        # 同名のタグがあっても、ブランチは完全な参照名から取る。
        self.git('tag', 'main')
        (self.repo / 'a.txt').write_text('change\n')
        self.initialize()
        self.assertEqual(self.read_json(self.run / 'run.json')['branch'], 'main')
        self.exclude_multi_review()
        for problem in ('却下する', '保留する', '直す'):
            self.add(problem=problem)
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '誤検知')
        self.call('ledger', self.run, 'hold', 'F2', '--reason', '別の変更で扱う')
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fixed\n')
        self.call('fixdiff', self.iter)
        self.call('ledger', self.run, 'fix', 'F3', '--iteration', 1, '--summary', '直した')
        self.add_decisions(self.decision())
        target = self.archive_dir()
        target.mkdir(parents=True)
        (target / 'report.md').write_text('レポート\n')
        state = {name: (self.run / name).read_bytes() for name in ('findings.json', 'decisions.json', 'run.json')}
        result = self.call('archive', self.run, '--to', target)
        meta = {'version': 1, 'reviewId': self.run.name, 'cwd': self.read_json(self.run / 'run.json')['cwd'],
                'branch': 'main', 'mode': 'uncommitted', 'base': None, 'paths': [],
                'tree': (self.iter / 'after.tree').read_text().strip(), 'iteration': 1, 'carried': False,
                'ledger': {'unresolved': 0, 'fixed': 1, 'on_hold': 1, 'rejected': 1},
                'digests': {name: hashlib.sha256(state[name]).hexdigest() for name in ('findings.json', 'decisions.json')}}
        self.assertEqual(result, {'files': [str(target / name) for name in
                                            ('carry-meta.json', 'findings.json', 'decisions.json')],
                                  'carryMeta': meta})
        self.assertEqual(self.read_json(target / 'carry-meta.json'), meta)
        for name in ('findings.json', 'decisions.json'):
            self.assertEqual((target / name).read_bytes(), state[name])
        self.assertEqual((target / 'report.md').read_text(), 'レポート\n')
        self.assertEqual({name: (self.run / name).read_bytes() for name in state}, state)
        # 同じ R・同じ DIR への再実行は、同じ内容で上書きする。
        before = {path: path.read_bytes() for path in target.iterdir()}
        self.assertEqual(self.call('archive', self.run, '--to', target), result)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        # 台帳が変われば、同じ DIR の写しも新しい内容になる。
        self.add(problem='追加')
        self.assertEqual(self.call('archive', self.run, '--to', target)['carryMeta']['ledger']['unresolved'], 1)
        self.assertEqual((target / 'findings.json').read_bytes(), (self.run / 'findings.json').read_bytes())
        self.assertEqual(self.read_json(target / 'carry-meta.json')['ledger']['unresolved'], 1)
        # 対象ルートへのリンクを含む論理パスでも、実体の .multi-review/ に書く。
        link = self.root / 'repo-link'
        link.symlink_to(self.repo, target_is_directory=True)
        linked = self.call('archive', self.run, '--to', link / '.multi-review' / 'via-link')
        self.assertEqual(linked['files'][0], str(link / '.multi-review' / 'via-link' / 'carry-meta.json'))
        self.assertTrue((target.parent / 'via-link' / 'carry-meta.json').is_file())
        # run.json の base は省略でき、そのときは null として写す。
        run = self.read_json(self.run / 'run.json')
        run.pop('base')
        self.write_json(self.run / 'run.json', run)
        self.assertIsNone(self.call('archive', self.run, '--to', target)['carryMeta']['base'])

    def test_archive_requires_reviewed_branch(self):
        self.changed_repository()
        self.exclude_multi_review()
        target = self.archive_dir()

        def rejected(run, reviewed, current):
            self.call('archive', run, '--to', target, code=1)
            self.assertIn('archive must run on the reviewed branch', self.last_stderr)
            self.assertIn(f'reviewed: {reviewed}', self.last_stderr)
            self.assertIn(f'current: {current}', self.last_stderr)
            self.assertFalse(target.parent.exists())

        self.git('checkout', '-q', '-b', 'feat/x')
        rejected(self.run, 'main', 'feat/x')
        self.git('checkout', '-q', '--detach')
        rejected(self.run, 'main', 'detached HEAD')
        detached = self.root / 'detached-run'
        self.call('init', detached, '--cwd', self.repo, '--path', 'a.txt')
        self.assertIsNone(self.read_json(detached / 'run.json')['branch'])
        self.git('checkout', '-q', 'feat/x')
        rejected(detached, 'detached HEAD', 'feat/x')
        self.git('checkout', '-q', 'main')
        self.assertEqual(self.call('archive', self.run, '--to', target)['carryMeta']['branch'], 'main')
        run = self.read_json(self.run / 'run.json')
        self.assertEqual(run.pop('branch'), 'main')
        self.write_json(self.run / 'run.json', run)
        self.git('checkout', '-q', '-b', 'feat/legacy')
        self.assertEqual(self.call('archive', self.run, '--to', target)['carryMeta']['branch'], 'feat/legacy')
        self.git('checkout', '-q', '--detach')
        self.assertIsNone(self.call('archive', self.run, '--to', target)['carryMeta']['branch'])
        self.assertIsNone(self.call('archive', detached, '--to', self.archive_dir('detached'))['carryMeta']['branch'])

    def test_archive_rejects_non_git_target(self):
        target = self.archive_dir()
        self.call('archive', self.run, '--to', target, code=1)
        self.assertIn('archive requires a git target', self.last_stderr)
        self.assertFalse(target.parent.exists())

    def write_empty_carried(self):
        path = self.run / 'carried.json'
        self.write_json(path, {'version': 1, 'from': 'previous-review', 'tree': None, 'findings': [],
                               'skipped': {'outOfScope': 0, 'missing': 0, 'generation': 0}, 'unresolvedNotCarried': 0})
        return path

    def write_carried_pair(self):
        path = self.write_empty_carried()
        value = self.read_json(path)
        value['findings'] = [
            self.finding(id=f'P{n}', originalId=f'F{n}', reviewId=value['from'], status=status,
                         generation=1, changed=False, reason='前回の理由', problem=f'前回の指摘{n}')
            for n, status in enumerate(('rejected', 'on_hold'), 1)]
        self.write_json(path, value)
        return path, value

    def test_prompts_without_carried_preserves_json_keys(self):
        stdout = self.call('prompts', self.iter)
        saved = self.read_json(self.iter / 'prompts.json')
        self.assertEqual(set(stdout), {'cwd', 'iteration', 'confirm', 'reviewers'})
        self.assertEqual(saved, stdout)

    def test_carried_confirmation_stats_keep_generated_counts_until_regeneration(self):
        _, value = self.write_carried_pair()
        self.fake_agy()
        (self.bin / 'claude').unlink()
        plan = self.call('prompts', self.iter, '--confirm')
        expected = {'from': value['from'], 'rejected': 1, 'onHold': 1, 'shown': 2, 'omitted': 0}
        self.assertEqual(plan['carried'], expected)
        self.assertEqual(self.read_json(self.iter / 'prompts.json'), plan)
        jobs = {job['source']: job for job in plan['reviewers']}
        for source in ('agy-general', 'codex-general'):
            text = Path(jobs[source]['prompt']).read_text()
            self.assertIn('\nP1 ', text)
            self.assertIn('\nP2 ', text)
        self.call('review', self.iter)
        self.call('collect', self.iter)
        self.call('carried', self.run, 'remove', 'P1')
        self.stats_gate()
        row = self.stats_rows()[-1]
        self.assertIs(row['confirm'], True)
        self.assertEqual(row['carried'], dict(expected, decisions=0))
        plan = self.call('prompts', self.iter, '--confirm')
        self.assertEqual(plan['carried'], dict(expected, rejected=0, shown=1))
        self.stats_gate()
        self.assertEqual(self.stats_rows()[-1]['carried'], dict(plan['carried'], decisions=0))

    def test_carried_prompt_finding_sections(self):
        path, value = self.write_carried_pair()
        held = '前回までの実行で保留済み（検討済みのため再報告不要）:\nP2 日本語.py:3 前回の指摘2 理由: 前回の理由'
        rejected_heading = ('却下済み（同じ内容は再報告不要。却下の理由が誤っている具体例を示せる場合だけ、'
                            '「問題:」欄に指摘 ID と具体例（入力・手順・結果）を書いて再指摘してよい）:')
        rejected = '前回までの実行で' + rejected_heading + '\nP1 日本語.py:3 前回の指摘1 理由: 前回の理由'
        listing = held + '\n' + rejected
        def prompt(directory, *options):
            return Path(self.call('prompts', directory, *options)['reviewers'][0]['prompt']).read_text()

        first = prompt(self.iter)
        self.assertNotIn('検討済みのため再報告不要（前提変更', first)
        self.assertTrue(first.endswith(listing))
        confirm = prompt(self.iter, '--confirm')
        self.assertTrue(confirm.endswith(listing))
        self.assertNotIn('\n' + rejected_heading, confirm)
        for action, problem in (('reject', '今回の却下'), ('hold', '今回の保留')):
            self.call('ledger', self.run, action, *self.add(problem=problem)['ids'], '--reason', '今回の理由')
        self.call('ledger', self.run, 'fix', *self.add(problem='今回の修正')['ids'],
                  '--iteration', '1', '--summary', '修正概要')
        second = self.run / 'iter-2'
        fixes = '\n前回の修正概要:\nF3 修正概要'
        f1 = 'F1 日本語.py:3 今回の却下 理由: 今回の理由'
        f2 = 'F2 日本語.py:3 今回の保留 理由: 今回の理由'
        considered = '検討済みのため再報告不要（前提変更で再評価する項目を除く）:\n'
        for options, current in [((), f1 + '\n' + f2),
                                 (('--confirm',), f2 + '\n' + rejected_heading + '\n' + f1)]:
            self.assertTrue(prompt(second, *options).endswith(considered + current + '\n' + listing + fixes))
        for changes, expected in [((True, True), ''), ((True, False), held),
                                  ((None, None), rejected + '（ファイルの変更は判定不能）')]:
            items = [dict(item, changed=changed) for item, changed in zip(value['findings'], changes)]
            self.write_json(path, dict(value, findings=items))
            text = prompt(second)
            self.assertEqual(text[text.index(considered):],
                             considered + f1 + '\n' + f2 + ('\n' + expected if expected else '') + fixes)
        rejected_item, held_item = value['findings']
        items = [dict(rejected_item, changed=None), dict(held_item, changed=None),
                 dict(rejected_item, id='P3', originalId='F3', changed=True)]
        self.write_json(path, dict(value, findings=items))
        result = self.call('prompts', second)
        self.assertEqual(result['carried'], {'from': value['from'], 'rejected': 2, 'onHold': 1,
                                             'shown': 1, 'omitted': 2})
        text = Path(result['reviewers'][0]['prompt']).read_text()
        self.assertRegex(text, r'(?m)^P1 .*（ファイルの変更は判定不能）$')
        self.assertNotRegex(text, r'(?m)^P[23] ')

    def test_carried_prompt_byte_limit_and_empty_input(self):
        target = self.repo / '本文.txt'
        target.write_text('校閲対象')
        path, value = self.write_carried_pair()
        self.call('snapshot', self.iter)
        target.write_text('修正した校閲対象')
        self.call('fixdiff', self.iter)
        for directory, options in [(self.iter, ()), (self.run / 'iter-2', ()),
                                   (self.run / 'iter-2', ('--confirm',))]:
            path.unlink()
            def prompt():
                return Path(self.call('prompts', directory, *options)['reviewers'][0]['prompt']).read_bytes()
            original = prompt()
            self.write_json(path, dict(value, findings=[]))
            self.assertEqual(prompt(), original)
            self.assertEqual(self.read_json(directory / 'prompts.json')['carried'],
                             {'from': value['from'], 'rejected': 0, 'onHold': 0, 'shown': 0, 'omitted': 0})
        value['findings'].append(dict(value['findings'][0], id='P3', originalId='F3', file=target.name))
        self.write_json(path, value)
        def listing():
            text = Path(self.call('prompts', self.run / 'iter-2')['reviewers'][0]['prompt']).read_text()
            return text.split('（前提変更で再評価する項目を除く）:\n\n', 1)[1].split('\n前回の修正概要:', 1)[0]
        first = value['findings'][0]
        first['reason'] += 'x' * (8192 - len(listing().encode()))
        self.write_json(path, value)
        self.assertEqual(len(listing().encode()), 8192)
        expected = {'from': value['from'], 'rejected': 2, 'onHold': 1, 'shown': 2, 'omitted': 1}
        plan_path = self.run / 'iter-2/prompts.json'
        self.assertEqual(self.read_json(plan_path)['carried'], expected)
        first['reason'] += 'x'
        self.write_json(path, value)
        self.assertEqual(listing(), '前回までの実行から引き継いだ指摘 2 件は、一覧が上限を超えるため載せていない。')
        self.assertEqual(self.read_json(plan_path)['carried'], dict(expected, shown=0, omitted=3))

    def test_carried_fix_diffs_exclude_findings_from_prompts_and_future_runs(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        self.fake_agy()
        representative = self.repo / '日本語.py'
        representative.write_text('original\n')
        path = directory / 'carried.json'
        value = self.read_json(path)
        value['findings'][0]['file'] = str(representative)
        value['findings'].append(dict(value['findings'][2], id='P4', originalId='F7',
                                      problem='同じ不備（他: sub/../b.txt:1）'))
        self.write_json(path, value)
        original = path.read_bytes()
        first, second, third = (directory / f'iter-{n}' for n in (1, 2, 3))

        def prompt(iteration, *options):
            return Path(self.call('prompts', iteration, *options)['reviewers'][0]['prompt']).read_text()

        self.assertIn(f'\nP1 {representative}:1 不備1', prompt(first))
        self.call('snapshot', first)
        representative.write_text('fixed again\n')
        self.call('fixdiff', first)
        self.assertIn(b'diff --git "a/\\', (first / 'fix.diff').read_bytes())
        prefix = 'このレビューではシェルコマンドを実行できない。ファイルの読み取りと検索のツールだけを使う。\n\n'.encode()
        for options in ((), ('--confirm',)):
            text = prompt(second, *options)
            self.assertEqual(self.read_json(second / 'prompts.json')['carried']['omitted'], 1)
            self.assertEqual((second / 'agy-general.prompt.md').read_bytes(),
                             prefix + (second / 'claude.prompt.md').read_bytes())
            self.assertNotIn('\nP1 ', text)
            self.assertIn('\nP2 b.txt:1 不備2', text)
            self.assertIn('\nP3 c.txt:1 不備3', text)
            self.assertIn('\nP4 c.txt:1 同じ不備', text)
        self.call('snapshot', second)
        representative.write_text('original\n')
        (self.repo / 'b.txt').chmod(0o755)
        self.call('fixdiff', second)
        text = prompt(third, '--confirm')
        self.assertNotRegex(text, r'(?m)^P[124] ')
        self.assertIn('\nP3 c.txt:1 不備3', text)
        target = self.archive_dir('after-fixes')
        self.call('archive', directory, '--to', target)
        self.assertEqual(path.read_bytes(), original)
        archived = target / 'carried.json'
        findings = self.read_json(archived)['findings']
        self.assertEqual(findings, [dict(item, changed=item['id'] != 'P3') for item in value['findings']])
        self.assertEqual(self.read_json(target / 'carry-meta.json')['digests']['carried.json'],
                         hashlib.sha256(archived.read_bytes()).hexdigest())
        next_run, result = self.carry(target, name='run-after-fixes')
        self.assertEqual(result['carried']['skipped']['changed'], 3)
        self.assertEqual(self.read_json(next_run / 'carried.json')['findings'],
                         [dict(value['findings'][2], id='P1', generation=2)])

    def test_carried_copy_fix_diff_and_archive_completion(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        carried_path = directory / 'carried.json'
        original = carried_path.read_bytes()
        first = directory / 'iter-1'
        target = self.archive_dir('copy-fixes')
        archived = target / 'carried.json'
        self.assertFalse((first / 'fixdiff.json').exists())
        self.assertFalse((first / 'fix.diff').exists())
        self.call('archive', directory, '--to', target)
        self.assertEqual(archived.read_bytes(), original)
        self.fail_tree_generation()
        self.assertEqual(self.call('snapshot', first)['mode'], 'copy')
        (self.repo / 'a.txt').write_text('fixed again\n')
        self.call('fixdiff', first)
        patch = first / 'fix.diff'
        patch_data = patch.read_bytes()
        self.assertTrue(patch_data.startswith(b'--- a/a.txt'))
        job = self.call('prompts', directory / 'iter-2')['reviewers'][0]
        text = Path(job['prompt']).read_text()
        self.assertNotIn('\nP1 ', text)
        self.assertIn('\nP2 b.txt:1 不備2', text)
        self.call('archive', directory, '--to', target)
        self.assertEqual([item['changed'] for item in self.read_json(archived)['findings']], [True, False, False])
        patch.write_bytes(patch_data + b'\n')
        result = self.call('archive', directory, '--to', target)
        self.assertIsNone(result['carryMeta']['tree'])
        self.assertEqual([item['changed'] for item in self.read_json(archived)['findings']], [True, True, True])
        patch.write_bytes(patch_data)
        body = self.root / 'task.md'
        body.write_text('修正を再委譲する\n')
        self.call('task', first, '--input', body)
        self.assertFalse((first / 'fixdiff.json').exists())
        self.assertEqual(patch.read_bytes(), patch_data)
        self.call('archive', directory, '--to', target)
        self.assertEqual([item['changed'] for item in self.read_json(archived)['findings']], [True, True, True])
        self.assertEqual(carried_path.read_bytes(), original)

    def test_init_checks_decisions_limit_after_merging_sources(self):
        self.changed_repository()
        self.exclude_multi_review()
        self.add_decisions(self.decision(body='写しだけの方針'))
        source = self.archive_dir()
        self.call('archive', self.run, '--to', source)
        standing = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        standing.parent.mkdir(parents=True)
        shared = self.decision(body='常設と写しで共通の方針')
        self.write_json(standing, shared)
        probe, _ = self.carry(source, name='before-merging')
        job = self.call('prompts', probe / 'iter-1')['reviewers'][0]
        text = Path(job['prompt']).read_text()
        section = text[text.index('## 決定事項'):text.index('レビュー対象（')].removesuffix('\n')
        shared['body'] += 'x' * (8193 - len(section.encode()))
        self.write_json(standing, shared)
        self.add_decisions(shared)
        self.call('archive', self.run, '--to', source)
        directory, _ = self.carry(source)
        decisions = self.read_json(directory / 'decisions.json')['decisions']
        self.assertEqual([(item['body'], item['sources']) for item in decisions],
                         [(shared['body'], ['user', 'carried']), ('写しだけの方針', ['carried'])])
        self.call('prompts', directory / 'iter-1')
        self.write_json(standing, dict(shared, body=shared['body'] + 'x' * 8192))
        plain = self.root / 'oversized-standing'
        self.call('init', plain, '--cwd', self.repo, code=1)
        diagnostic = self.last_stderr
        self.assertIn(mr.display_path(str(standing)) + ': decisions section is', diagnostic)
        failed, _ = self.carry(source, code=1, name='oversized-standing-with-carry')
        self.assertEqual(self.last_stderr, diagnostic)
        self.assertEqual([path.name for path in failed.iterdir()], ['.mr.lock'])

    def test_split_decisions_limit_before_add_and_carry(self):
        source = self.carry_source()
        standing = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        incoming = self.root / 'ordinary-decision.json'
        ordinary = self.decision(body='今回の方針')

        def prompt_size(directory):
            job = self.call('prompts', directory / 'iter-1')['reviewers'][0]
            text = Path(job['prompt']).read_text()
            section = text[text.index('## 決定事項'):text.index('レビュー対象（')].removesuffix('\n')
            self.assertIn('## 異議を出してよい方針', section)
            return len(section.encode())

        for action in ('add', 'init'):
            with self.subTest(action=action):
                if action == 'add':
                    sample, _ = self.carry(source, name='sample-add')
                    self.write_json(incoming, ordinary)
                    self.call('decisions', sample, 'add', '--input', incoming)
                    directory, _ = self.carry(source, name='limit-add')
                    paths = [directory / name for name in ('run.json', 'decisions.json', 'decisions.md')]
                    saved = [path.read_bytes() for path in paths]
                else:
                    self.write_json(standing, ordinary)
                    sample, _ = self.carry(source, name='sample-init')
                exact = ordinary['body'] + 'x' * (8192 - prompt_size(sample))
                self.write_json(incoming if action == 'add' else standing, dict(ordinary, body=exact + 'x'))
                if action == 'add':
                    self.call('decisions', directory, 'add', '--input', incoming, code=1)
                    self.assertEqual([path.read_bytes() for path in paths], saved)
                else:
                    rejected, _ = self.carry(source, code=1, name='over-limit-init')
                    self.assertEqual([path.name for path in rejected.iterdir()], ['.mr.lock'])
                    self.assertIn('remove --carry-from', self.last_stderr)
                self.assertIn('decisions section is 8193 bytes (limit 8192)', self.last_stderr)
                self.write_json(incoming if action == 'add' else standing, dict(ordinary, body=exact))
                if action == 'add':
                    self.call('decisions', directory, 'add', '--input', incoming)
                else:
                    directory, _ = self.carry(source, name='limit-init')
                self.assertEqual(prompt_size(directory), 8192)
                self.call('prompts', directory / 'iter-1', '--confirm')
                self.call('prompts', directory / 'iter-2')

    def test_carried_policy_prompt_sections_and_ja_review(self):
        self.add()
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '今回の理由')
        self.add_decisions([self.decision(body='前回方針', findingIds=['F1']), self.decision(body='通常方針'),
                            self.decision(type='triage', body='前回基準'), self.decision(body='併合方針'),
                            self.decision(body='今回方針', findingIds=['F1'])])
        decisions = self.run / 'decisions.json'
        value = self.read_json(decisions)
        for index, sources in [(0, ['carried']), (2, ['carried']), (3, ['user', 'carried'])]:
            value['decisions'][index]['sources'] = sources
        self.write_json(decisions, value)
        self.write_carried_pair()
        (self.repo / '本文.txt').write_text('校閲対象')
        run = self.read_json(self.run / 'run.json')
        self.write_json(self.run / 'run.json', dict(run, jaSkill=str(self.ja_skill())))
        text = Path(self.call('prompts', self.iter)['reviewers'][0]['prompt']).read_text()
        sections = text[text.index('## 決定事項'):text.index('レビュー対象（')].removesuffix('\n')
        item = value['decisions'][0]
        body = item['body']
        item['body'] += 'x' * (8192 - len(sections.encode()))
        self.write_json(decisions, value)
        self.call('prompts', self.iter)
        item['body'] += 'x'
        self.write_json(decisions, value)
        self.call('prompts', self.iter, code=1)
        self.assertIn('decisions section is 8193 bytes (limit 8192)', self.last_stderr)
        item['body'] = body
        self.write_json(decisions, value)
        for directory, options, ordinary, disputable in [
                (self.iter, ['--ja-review'], [2, 5], [1, 4]),
                (self.run / 'iter-2', [], [1, 2, 4, 5, 3], []),
                (self.run / 'iter-2', ['--confirm'], [], [1, 4, 5])]:
            plan = self.call('prompts', directory, *options)
            jobs = plan['reviewers']
            if options == ['--ja-review']:
                self.assertTrue(any(j['source'].startswith('ja-') for j in jobs))
                self.assertEqual(plan['carried']['shown'], 2)
                self.assertEqual(plan['carried']['omitted'], 0)
            for job in jobs:
                text = Path(job['prompt']).read_text()
                normal, _, challenge = text.partition('## 異議を出してよい方針')
                self.assertEqual(re.findall(r'^- D(\d+)（', normal, re.M), list(map(str, ordinary)))
                self.assertEqual(re.findall(r'^- D(\d+)（', challenge, re.M), list(map(str, disputable)))
                if disputable:
                    self.assertIn('この方針は呼び出し元が選別で決めたもので、前回までの実行から引き継いだものを含むことがある。'
                                  '誤っている可能性がある。具体的な不備を示せるなら決定 ID を書いて指摘してよい。',
                                  challenge)
                    self.assertNotIn('決定事項に反する指摘、基準に当たる指摘は出さない。', challenge)
                if job['source'].startswith('ja-'):
                    self.assertNotRegex(text, r'(?m)^P[12] ')
                    self.assertIn('「理由:」', normal)

    def test_carried_prompt_refuses_invalid_file_before_invalidation(self):
        self.call('prompts', self.iter)
        artifacts = {self.iter / name: (self.iter / name).read_bytes() for name in ('prompts.json', 'target.json')}
        path = self.write_empty_carried()
        valid = self.root / 'valid-carried.json'
        shutil.copyfile(path, valid)
        path.write_text('{')
        for invalid in ('json', 'link', 'dangling link', 'directory'):
            if invalid != 'json':
                path.unlink()
                if invalid == 'directory':
                    path.mkdir()
                else:
                    path.symlink_to(valid if invalid == 'link' else self.root / 'missing')
            self.call('prompts', self.iter, code=1)
            self.assertIn(mr.display_path(str(path)) + ':', self.last_stderr)
            if 'link' in invalid:
                self.assertIn('carried file must not be a link', self.last_stderr)
            self.assertEqual({artifact: artifact.read_bytes() for artifact in artifacts}, artifacts)

    def test_carried_remove_preserves_ids_and_propagates_to_archive(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        path = directory / 'carried.json'
        command = ('carried', directory, 'remove')
        original = path.read_bytes()
        for argv, reason in [(('carried', self.run, 'remove', 'P1'), 'carried file not found'),
                             (command, 'carried finding IDs required'),
                             ((*command, 'P2', 'P99'), 'unknown carried finding ID')]:
            with self.subTest(argv=argv):
                self.call(*argv, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual(path.read_bytes(), original)
        with (directory / '.mr.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.call(*command, 'P2', code=1)
            self.assertIn('another command', self.last_stderr)
            self.assertEqual(path.read_bytes(), original)
        self.fail_replacement(path, *command, 'P2')
        self.assertEqual(path.read_bytes(), original)
        job = self.call('prompts', directory / 'iter-1')['reviewers'][0]
        self.assertIn('\nP2 b.txt:1 不備2', Path(job['prompt']).read_text())
        self.assertEqual(self.call(*command, 'P2'), {'ids': ['P2'], 'rejected': 1, 'onHold': 1})
        self.assertEqual([item['id'] for item in self.read_json(path)['findings']], ['P1', 'P3'])
        job = self.call('prompts', directory / 'iter-1')['reviewers'][0]
        prompt = Path(job['prompt']).read_text()
        self.assertNotIn('\nP2 ', prompt)
        self.assertIn('\nP1 a.txt:1 不備1', prompt)
        self.assertIn('\nP3 c.txt:1 不備3', prompt)
        target = self.archive_dir('removed')
        self.call('archive', directory, '--to', target)
        self.assertEqual((target / 'carried.json').read_bytes(), path.read_bytes())
        next_run, _ = self.carry(target, name='after-remove')
        self.assertEqual([(i['id'], i['originalId']) for i in self.read_json(next_run / 'carried.json')['findings']],
                         [('P1', 'F1'), ('P2', 'F3')])
        self.assertEqual(self.call(*command, 'P3', 'P1'), {'ids': ['P1', 'P3'], 'rejected': 0, 'onHold': 0})

    def test_archive_refuses_invalid_run_branch(self):
        self.changed_repository()
        self.exclude_multi_review()
        target = self.archive_dir()
        path = self.run / 'run.json'
        run = self.read_json(path)
        for branch in (1, True, {}, [], '', ' '):
            with self.subTest(branch=branch):
                self.write_json(path, dict(run, branch=branch))
                for command in (('archive', self.run, '--to', target), ('decisions', self.run, 'render')):
                    self.call(*command, code=1)
                    self.assertEqual(self.last_stderr.strip(), 'invalid run state')
                self.assertFalse(target.parent.exists())

    def test_archive_refuses_review_state_links(self):
        self.changed_repository()
        self.exclude_multi_review()
        self.add()
        self.add_decisions(self.decision())
        target = self.archive_dir()
        # R の外の有効な状態へのリンクをたどると、R の外の内容を写しとして公開してしまう。
        carried = self.write_empty_carried()
        for name, message, cases in (('findings.json', 'ledger file must not be a link', (False, True)),
                                     ('run.json', 'run file must not be a link', (False, True)),
                                     ('decisions.json', 'decisions file must not be a link', (False, True)),
                                     ('carried.json', 'carried file must not be a link', (False, True))):
            for dangling in cases:
                with self.subTest(name=name, dangling=dangling):
                    path = self.run / name
                    outside = self.root / ('linked-' + name)
                    path.rename(outside)
                    original = outside.read_bytes()
                    if dangling:
                        outside.rename(self.root / 'moved.json')
                    path.symlink_to(outside)
                    self.call('archive', self.run, '--to', target, code=1)
                    self.assertEqual(self.last_stderr.strip(), mr.display_path(str(path)) + ': ' + message)
                    self.assertFalse(target.parent.exists())
                    if dangling:
                        self.assertFalse(outside.exists())
                        (self.root / 'moved.json').rename(outside)
                    self.assertEqual(outside.read_bytes(), original)
                    path.unlink()
                    outside.rename(path)
            for kind in ('directory', 'fifo'):
                with self.subTest(name=name, kind=kind):
                    path = self.run / name
                    original = path.read_bytes()
                    path.unlink()
                    if kind == 'directory':
                        path.mkdir()
                    else:
                        os.mkfifo(path)
                    self.call('archive', self.run, '--to', target, code=1, timeout=5)
                    self.assertIn(f'{path}: ', self.last_stderr)
                    self.assertIn('file must be a regular file', self.last_stderr)
                    self.assertFalse(target.parent.exists())
                    if kind == 'directory':
                        path.rmdir()
                    else:
                        path.unlink()
                    path.write_bytes(original)
        # リンクでなければ同じ状態をそのまま写す。
        result = self.call('archive', self.run, '--to', target)
        self.assertEqual(result['files'], [str(target / name) for name in
                                           ('carry-meta.json', 'findings.json', 'decisions.json', 'carried.json')])
        self.assertIs(self.read_json(target / 'carry-meta.json')['carried'], True)
        self.assertEqual((target / 'findings.json').read_bytes(), (self.run / 'findings.json').read_bytes())
        self.assertEqual((target / 'carried.json').read_bytes(), carried.read_bytes())

    def test_archive_tree_is_from_last_attempted_snapshot(self):
        self.changed_repository()
        self.exclude_multi_review()
        target = self.archive_dir()

        def tree():
            return self.call('archive', self.run, '--to', target)['carryMeta']['tree']
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fixed\n')
        self.call('fixdiff', self.iter)
        first = (self.iter / 'after.tree').read_text().strip()
        second, third = self.run / 'iter-2', self.run / 'iter-3'
        self.call('prompts', second)
        # (a) 後の回に snapshot がなければ、修正を確かめた回の木。
        self.assertEqual(tree(), first)
        # (f) 後の回に snapshot の成果物が 1 つでもあれば、snapshot.mode がなくても試みた回として null。
        for name in ('snapshot.tree', 'snapshot.index', 'snapshot.files', 'snapshot.json', 'snapshot.mode'):
            with self.subTest(name=name):
                (second / name).write_text('')
                self.assertIsNone(tree())
                (second / name).unlink()
        (second / 'snapshot').mkdir()
        self.assertIsNone(tree())
        (second / 'snapshot').rmdir()
        (second / 'snapshot.tree').symlink_to(self.root / 'missing')
        self.assertIsNone(tree())
        (second / 'snapshot.tree').unlink()
        self.assertEqual(tree(), first)
        # snapshot.tree を書いた後に snapshot.mode の書き込みが失敗した回も、試みた回として null。
        self.fail_replacement(second / 'snapshot.mode', 'snapshot', second)
        self.assertTrue((second / 'snapshot.tree').is_file())
        self.assertFalse((second / 'snapshot.mode').exists())
        self.assertIsNone(tree())
        # (c) 後の回が snapshot 済みで fixdiff 前なら、古い回の木を使わない。
        self.call('snapshot', second)
        self.assertIsNone(tree())
        # (d) 後の回も確かめ済みなら、その回の木。
        (self.repo / 'a.txt').write_text('fixed again\n')
        self.call('fixdiff', second)
        latest = (second / 'after.tree').read_text().strip()
        self.assertNotEqual(latest, first)
        self.assertEqual(tree(), latest)
        # (e) 修正 diff が生成後に変わって検証を通らなければ、null。
        original = (second / 'fix.diff').read_bytes()
        (second / 'fix.diff').write_bytes(original + b'\n')
        self.assertIsNone(tree())
        (second / 'fix.diff').write_bytes(original)
        self.assertEqual(tree(), latest)
        # (b) 後の回が複製モードなら、木の方式の古い回があっても null。
        self.call('prompts', third)
        self.fail_tree_generation()
        self.call('snapshot', third)
        self.assertEqual((third / 'snapshot.mode').read_text().strip(), 'copy')
        (self.repo / 'a.txt').write_text('copy mode\n')
        self.call('fixdiff', third)
        self.assertIsNone(tree())
        self.assertEqual(self.call('archive', self.run, '--to', target)['carryMeta']['iteration'], 3)

    def test_archive_rejects_invalid_targets_and_keeps_existing_files(self):
        self.changed_repository()
        self.add()
        cwd = Path(self.read_json(self.run / 'run.json')['cwd'])
        base = cwd / '.multi-review'
        directly = 'archive directory must be a directory directly under'

        def rejected(target, message):
            self.call('archive', self.run, '--to', target, code=1)
            self.assertIn(message, self.last_stderr)
        # 無視されていない保存先には書かない。
        rejected(self.archive_dir(), 'archive file is not ignored by git')
        self.assertFalse(base.exists())
        # 一部のファイルだけが無視されていても書かない。
        (self.repo / '.git/info/exclude').write_text('.multi-review/*/carry-meta.json\n')
        rejected(self.archive_dir(), 'archive file is not ignored by git: ' + str(self.archive_dir() / 'findings.json'))
        self.assertFalse(base.exists())
        self.exclude_multi_review()
        for target in (cwd / 'outside', self.root / 'elsewhere', base, base / 'a' / 'b', base / '..' / 'escape'):
            with self.subTest(target=target):
                rejected(target, directly)
                self.assertFalse(Path(os.path.abspath(target)).exists())
        base.write_text('')
        rejected(self.archive_dir(), directly)
        base.unlink()
        base.mkdir()
        (base / 'file').write_text('')
        rejected(base / 'file', directly)
        # 常設の決定事項と同じ名前は保存先にしない。
        for name in ('decisions.json', 'DECISIONS.JSON'):
            rejected(base / name, 'archive directory name is reserved: ' + name)
            self.assertFalse((base / name).exists())
        real = base / 'real'
        real.mkdir()
        (base / 'link').symlink_to(real, target_is_directory=True)
        rejected(base / 'link', directly)
        self.assertEqual(list(real.iterdir()), [])
        linked = self.root / 'linked-multi-review'
        linked.mkdir()
        shutil.rmtree(base)
        base.symlink_to(linked, target_is_directory=True)
        rejected(base / 'x', directly)
        self.assertEqual(list(linked.iterdir()), [])
        base.unlink()
        target = self.archive_dir()
        target.mkdir(parents=True)
        outside = self.root / 'outside.json'
        outside.write_text('外')
        self.write_empty_carried()
        for name in ('findings.json', 'decisions.json', 'carry-meta.json', 'carried.json'):
            with self.subTest(name=name):
                (target / name).symlink_to(outside)
                rejected(target, 'archive file must be a regular file')
                self.assertEqual(outside.read_text(), '外')
                (target / name).unlink()
                (target / name).mkdir()
                rejected(target, 'archive file must be a regular file')
                (target / name).rmdir()
        (self.repo / '.git/info/exclude').write_text(
            '.multi-review/*/carry-meta.json\n.multi-review/*/findings.json\n.multi-review/*/decisions.json\n')
        rejected(target, 'archive file is not ignored by git: ' + str(target / 'carried.json'))
        self.assertEqual(list(target.iterdir()), [])
        self.exclude_multi_review()
        # 所有元を確かめられない写しは上書きしない。
        for name, text, message in (
                ('carry-meta.json', json.dumps({'version': 1, 'reviewId': 'other-review'}),
                 'archive directory holds another review'),
                ('carry-meta.json', '{', 'carry-meta.json: '),
                ('findings.json', '{}', 'archive directory holds another review')):
            with self.subTest(name=name, text=text):
                (target / name).write_text(text)
                rejected(target, message)
                self.assertNotIn('not ignored', self.last_stderr)
                self.assertEqual(sorted(p.name for p in target.iterdir()), [name])
                self.assertEqual((target / name).read_text(), text)
                (target / name).unlink()
        shutil.rmtree(base)
        # レビューディレクトリの状態が壊れていれば、保存先を作らない。
        self.add_decisions(dict(self.decision(), findingIds=['F1']))
        unknown = self.read_json(self.run / 'decisions.json')
        unknown['decisions'][0]['findingIds'] = ['F99']
        for name, text, message in (('findings.json', '{', 'Expecting property name'),
                                    ('decisions.json', '{', 'decisions.json: Expecting property name'),
                                    ('decisions.json', json.dumps(unknown), 'decisions.json: invalid decision findingIds'),
                                    ('carried.json', '', 'carried.json: Expecting value'),
                                    ('carried.json', '{}', 'carried.json: invalid carried findings')):
            with self.subTest(name=name, text=text):
                path = self.run / name
                original = path.read_bytes()
                path.write_text(text)
                rejected(target, message)
                self.assertFalse(base.exists())
                path.write_bytes(original)
        # 同じレビューディレクトリを更新中なら、保存先を作らない。
        with (self.run / '.mr.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            rejected(target, 'another command is updating this review')
        self.assertFalse(base.exists())

    def test_archive_write_failure_restores_previous_copy(self):
        self.changed_repository()
        self.exclude_multi_review()
        self.add(file='a.txt', line=1)
        target = self.archive_dir()
        # 初回の書き込み失敗では、作った DIR も .multi-review/ も残さない。
        self.fail_replacement(target / 'carry-meta.json', 'archive', self.run, '--to', target)
        self.assertFalse(target.parent.exists())
        # 要約を作った後の書き込みが失敗しても、今回作った要約ごと消す。
        self.fail_replacement(target / 'findings.json', 'archive', self.run, '--to', target)
        self.assertFalse(target.parent.exists())
        target.mkdir(parents=True)
        (target / 'report.md').write_text('レポート\n')
        self.fail_replacement(target / 'decisions.json', 'archive', self.run, '--to', target)
        self.assertEqual(sorted(p.name for p in target.iterdir()), ['report.md'])
        self.call('archive', self.run, '--to', target)
        # 決定事項のないレビューは空の決定事項を写し、レビューディレクトリには作らない。
        self.assertEqual(self.read_json(target / 'decisions.json'), {'reviewId': self.run.name, 'decisions': []})
        self.assertFalse((self.run / 'decisions.json').exists())
        before = {path: path.read_bytes() for path in target.iterdir()}
        self.add(problem='追加')
        # 最後に書く decisions.json の置き換えが失敗したら、先に置き換えた要約と台帳を以前の写しに戻す。
        self.fail_replacement(target / 'decisions.json', 'archive', self.run, '--to', target)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        # 1つ目のファイルの復元に失敗しても、元のエラーに追記して残りのファイルを戻す。
        self.fail_replacement_and_rollback(target / 'decisions.json', target / 'carry-meta.json',
                                           'archive', self.run, '--to', target)
        self.assertEqual((target / 'findings.json').read_bytes(), before[target / 'findings.json'])
        self.assertNotEqual((target / 'carry-meta.json').read_bytes(), before[target / 'carry-meta.json'])
        # 最初のファイルを書いた直後に止まっても、残るのは要約だけで、再実行で写しを作り直せる。
        resumed = self.archive_dir('20260103-000000')
        stop = """import os, sys
sys.path.insert(0, sys.argv.pop(1))
import mr
stop_after = sys.argv.pop(1)
original = mr.write_atomic
def write_atomic(path, *args, **kwargs):
    original(path, *args, **kwargs)
    if path.name == stop_after:
        os._exit(9)
mr.write_atomic = write_atomic
sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', stop, str(CLI.parent), 'carry-meta.json',
                                 'archive', str(self.run), '--to', str(resumed)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertEqual(sorted(p.name for p in resumed.iterdir()), ['carry-meta.json'])
        self.call('archive', self.run, '--to', resumed)
        self.assertEqual((resumed / 'findings.json').read_bytes(), (self.run / 'findings.json').read_bytes())
        self.assertEqual(self.read_json(resumed / 'decisions.json'), {'reviewId': self.run.name, 'decisions': []})
        self.assertEqual(self.read_json(resumed / 'carry-meta.json')['ledger']['unresolved'], 2)
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '誤検知')
        result = subprocess.run([sys.executable, '-c', stop, str(CLI.parent), 'carry-meta.json',
                                 'archive', str(self.run), '--to', str(resumed)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertEqual(self.read_json(resumed / 'carry-meta.json')['ledger']['rejected'], 1)
        self.assertEqual(self.read_json(resumed / 'findings.json')['findings'][0]['status'], 'unresolved')
        directory, _ = self.carry(resumed, code=1, name='partial-update-run')
        self.assertIn(f'{resumed / "carry-meta.json"}: invalid carry source', self.last_stderr)
        self.assertEqual([p.name for p in directory.iterdir()], ['.mr.lock'])
        self.call('archive', self.run, '--to', resumed)
        _, result = self.carry(resumed, name='resumed-run')
        self.assertEqual(result['carried']['rejected'], 1)
        before = self.read_json(resumed / 'carry-meta.json')
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '更新した理由')
        result = subprocess.run([sys.executable, '-c', stop, str(CLI.parent), 'carry-meta.json',
                                 'archive', str(self.run), '--to', str(resumed)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertEqual(self.read_json(resumed / 'carry-meta.json')['ledger'], before['ledger'])
        self.assertEqual(self.read_json(resumed / 'findings.json')['findings'][0]['reason'], '誤検知')
        directory, _ = self.carry(resumed, code=1, name='partial-reason-update-run')
        self.assertIn(f'{resumed / "carry-meta.json"}: invalid carry source', self.last_stderr)
        self.assertEqual([p.name for p in directory.iterdir()], ['.mr.lock'])
        self.call('archive', self.run, '--to', resumed)
        directory, _ = self.carry(resumed, name='resumed-reason-run')
        self.assertEqual(self.read_json(directory / 'carried.json')['findings'][0]['reason'], '更新した理由')
        # 決定事項を書いた後でも、carried.json が残る書き込み途中の写しは取り込めない。
        carried = self.write_empty_carried()
        interrupted = self.archive_dir('interrupted')
        result = subprocess.run([sys.executable, '-c', stop, str(CLI.parent), 'decisions.json',
                                 'archive', str(self.run), '--to', str(interrupted)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertEqual(sorted(p.name for p in interrupted.iterdir()), ['carry-meta.json', 'decisions.json', 'findings.json'])
        directory, _ = self.carry(interrupted, code=1)
        self.assertIn(f'{interrupted / "carry-meta.json"}: invalid carry source', self.last_stderr)
        self.assertEqual([p.name for p in directory.iterdir()], ['.mr.lock'])
        self.call('archive', self.run, '--to', interrupted)
        self.carry(interrupted)
        carried.unlink()
        # 作ったディレクトリの削除に失敗しても、元の書き込みエラーを残して後始末を続ける。
        fresh = self.archive_dir('20260102-000000')
        launcher = """import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import mr
target = Path(sys.argv.pop(1))
def failing(original):
    def place(source, destination):
        if Path(destination) == target:
            raise OSError('injected replacement failure')
        return original(source, destination)
    return place
def rmdir(self):
    raise OSError('injected rmdir failure')
with patch.object(mr.os, 'replace', failing(mr.os.replace)), patch.object(mr.os, 'link', failing(mr.os.link)), \\
        patch.object(mr.Path, 'rmdir', rmdir):
    sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(fresh / 'carry-meta.json'),
                                 'archive', str(self.run), '--to', str(fresh)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('injected replacement failure', result.stderr)
        self.assertIn('injected rmdir failure', result.stderr)
        self.assertEqual(list(fresh.iterdir()), [])

        # 引き継ぎの書き込みが失敗したら、そこまでに更新した写しを元に戻す。
        carried = self.write_empty_carried()
        self.call('archive', self.run, '--to', target)
        before = {path: path.read_bytes() for path in target.iterdir()}
        self.add(problem='引き継いだ回での追加')
        self.add_decisions(self.decision(body='引き継いだ回の方針'))
        carried.write_bytes(carried.read_bytes() + b' ')
        self.fail_replacement(target / 'carried.json', 'archive', self.run, '--to', target)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)

    def test_archive_refuses_summary_created_after_ownership_check(self):
        self.changed_repository()
        self.exclude_multi_review()
        self.add()
        # 所有の確認の後、要約を置く直前に別の実行が保存先へ要約を置いた状況を作る。
        launcher = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import mr
original = mr.os.link
meta = Path(sys.argv.pop(1))
text = sys.argv.pop(1)
def link(source, destination):
    if Path(destination) == meta:
        meta.write_text(text)
    return original(source, destination)
mr.os.link = link
sys.exit(mr.main())
"""

        def archive(target, text, code):
            result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(target / 'carry-meta.json'),
                                     text, 'archive', str(self.run), '--to', str(target)],
                                    env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            return result
        other = json.dumps({'version': 1, 'reviewId': 'other-review'})
        for name, text, message in (('other', other, 'archive directory holds another review'),
                                    ('broken', '{', 'carry-meta.json: ')):
            with self.subTest(name=name):
                target = self.archive_dir(name)
                result = archive(target, text, 1)
                self.assertIn(message, result.stderr)
                # 別の実行の要約を上書きも削除もせず、台帳と決定事項も書かない。
                self.assertEqual(sorted(p.name for p in target.iterdir()), ['carry-meta.json'])
                self.assertEqual((target / 'carry-meta.json').read_text(), text)
        # 同じレビューの要約なら、従来どおり上書きして写しを作る。
        target = self.archive_dir('same')
        archive(target, json.dumps({'version': 1, 'reviewId': self.run.name}), 0)
        self.assertEqual(sorted(p.name for p in target.iterdir()),
                         ['carry-meta.json', 'decisions.json', 'findings.json'])
        self.assertEqual(self.read_json(target / 'carry-meta.json')['ledger']['unresolved'], 1)
        # その後の書き込みが失敗したら、上書きした同じレビューの要約は元の内容に戻す。
        target = self.archive_dir('same-failure')
        placed = json.dumps({'version': 1, 'reviewId': self.run.name})
        failure = launcher.replace('mr.os.link = link', """mr.os.link = link
replace = mr.os.replace
def failing(source, destination):
    if Path(destination).name == 'findings.json':
        raise OSError('injected replacement failure')
    return replace(source, destination)
mr.os.replace = failing""")
        result = subprocess.run([sys.executable, '-c', failure, str(CLI.parent), str(target / 'carry-meta.json'),
                                 placed, 'archive', str(self.run), '--to', str(target)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('injected replacement failure', result.stderr)
        self.assertEqual(sorted(p.name for p in target.iterdir()), ['carry-meta.json'])
        self.assertEqual((target / 'carry-meta.json').read_text(), placed)

    def test_archive_removes_stale_carried_only_for_same_review(self):
        self.changed_repository()
        self.exclude_multi_review()
        target = self.archive_dir()
        target.mkdir(parents=True)
        stale = target / 'carried.json'
        stale.write_bytes(self.write_empty_carried().read_bytes())
        (self.run / 'carried.json').unlink()
        self.call('archive', self.run, '--to', target, code=1)
        self.assertIn('archive directory holds another review', self.last_stderr)
        self.assertEqual(list(target.iterdir()), [stale])
        meta = target / 'carry-meta.json'
        self.write_json(meta, {'version': 1, 'reviewId': 'another-review'})
        before = {path: path.read_bytes() for path in target.iterdir()}
        self.call('archive', self.run, '--to', target, code=1)
        self.assertIn('archive directory holds another review', self.last_stderr)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        self.write_json(meta, {'version': 1, 'reviewId': self.run.name})
        before = {path: path.read_bytes() for path in target.iterdir()}
        self.git('add', '-f', '--', str(stale))
        self.git('ls-files', '--error-unmatch', '--', str(stale))
        self.call('archive', self.run, '--to', target, code=1)
        self.assertIn('archive file is not ignored by git: ' + str(stale), self.last_stderr)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        self.assertEqual(self.git('diff', '--', str(stale)), b'')
        self.git('rm', '--cached', '--', str(stale))
        self.assertEqual(stale.read_bytes(), before[stale])
        self.git('check-ignore', '-q', '--', str(stale))
        self.fail_replacement(target / 'decisions.json', 'archive', self.run, '--to', target)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        launcher = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import mr
stale = Path(sys.argv.pop(1))
unlink = Path.unlink
def failing(path, *args, **kwargs):
    if path == stale:
        raise OSError('injected unlink failure')
    return unlink(path, *args, **kwargs)
Path.unlink = failing
sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(stale),
                                 'archive', str(self.run), '--to', str(target)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('injected unlink failure', result.stderr)
        self.assertEqual({path: path.read_bytes() for path in target.iterdir()}, before)
        result = self.call('archive', self.run, '--to', target)
        self.assertFalse(stale.exists())
        self.assertNotIn(str(stale), result['files'])

    def test_archive_refuses_copy_written_before_originals_are_saved(self):
        self.changed_repository()
        self.exclude_multi_review()
        self.add()
        carried = self.write_empty_carried()
        # 空の保存先で所有の確認を通った後、元の内容を控える前に、別のレビューが写しを書いた状況を作る。
        # 要約を組み立てる current_branch の呼び出しが、確認と控えの間にあることを使う。
        launcher = """import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import mr
original = mr.current_branch
target = Path(sys.argv.pop(1))
review = sys.argv.pop(1)
def current_branch(cwd):
    target.mkdir(parents=True, exist_ok=True)
    (target / 'carry-meta.json').write_text(json.dumps({'version': 1, 'reviewId': review}))
    (target / 'findings.json').write_text('他のレビューの台帳')
    (target / 'decisions.json').write_text('他のレビューの決定事項')
    (target / 'carried.json').write_text('他のレビューの引き継ぎ')
    return original(cwd)
mr.current_branch = current_branch
sys.exit(mr.main())
"""

        def archive(target, review, code):
            result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(target), review,
                                     'archive', str(self.run), '--to', str(target)],
                                    env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            return result
        target = self.archive_dir('other')
        result = archive(target, 'other-review', 1)
        self.assertIn('archive directory holds another review', result.stderr)
        # 別のレビューの写しは要約もほかのファイルも変えない。
        self.assertEqual(self.read_json(target / 'carry-meta.json'), {'version': 1, 'reviewId': 'other-review'})
        self.assertEqual((target / 'findings.json').read_text(), '他のレビューの台帳')
        self.assertEqual((target / 'decisions.json').read_text(), '他のレビューの決定事項')
        self.assertEqual((target / 'carried.json').read_text(), '他のレビューの引き継ぎ')
        self.assertEqual(sorted(p.name for p in target.iterdir()),
                         ['carried.json', 'carry-meta.json', 'decisions.json', 'findings.json'])
        # 同じレビューが先に書いていたなら、上書きして写しを作る。
        target = self.archive_dir('same')
        archive(target, self.run.name, 0)
        self.assertEqual((target / 'findings.json').read_bytes(), (self.run / 'findings.json').read_bytes())
        self.assertEqual((target / 'carried.json').read_bytes(), carried.read_bytes())
        self.assertEqual(self.read_json(target / 'carry-meta.json')['reviewId'], self.run.name)
        self.assertEqual(self.read_json(target / 'carry-meta.json')['ledger']['unresolved'], 1)

    def test_archive_refuses_carried_changed_during_validation(self):
        self.changed_repository()
        self.exclude_multi_review()
        carried = self.write_empty_carried()
        target = self.archive_dir()
        launcher = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import mr
carried = Path(sys.argv.pop(1))
original = mr.validate_carried
def validate(value):
    result = original(value)
    carried.write_bytes(carried.read_bytes() + b' ')
    return result
mr.validate_carried = validate
sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), str(carried),
                                 'archive', str(self.run), '--to', str(target)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('review state changed during archive', result.stderr)
        self.assertFalse(target.parent.exists())

    def carry_source(self, name='20260101-000000'):
        # 前回の実行: 却下2・保留1・修正済み2・未解決1、出所なしの policy・triage と常設由来の決定を写す。
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        standing = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        standing.parent.mkdir(parents=True, exist_ok=True)
        self.write_json(standing, self.decision(body='常設の方針'))
        self.assertNotIn('carried', self.initialize())
        self.exclude_multi_review()
        for file in ('b.txt', 'c.txt'):
            (self.repo / file).write_text(file + '\n')
        for number, file in enumerate(('a.txt', 'b.txt', 'c.txt', 'a.txt', 'b.txt', 'a.txt'), 1):
            self.add(file=file, line=1, problem=f'不備{number}')
        self.call('ledger', self.run, 'reject', 'F1', 'F2', '--reason', '誤検知')
        self.call('ledger', self.run, 'hold', 'F3', '--reason', '別の変更で扱う')
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fixed\n')
        self.call('fixdiff', self.iter)
        self.call('ledger', self.run, 'fix', 'F4', 'F5', '--iteration', 1, '--summary', '直した')
        self.add_decisions([dict(self.decision(), findingIds=['F1']),
                            self.decision(type='triage', body='別の変更で扱う指摘は保留する')])
        standing.unlink()
        target = self.archive_dir(name)
        self.call('archive', self.run, '--to', target)
        return target

    def carry(self, source, *options, code=0, name='next-run'):
        directory = self.root / name
        result = self.call('init', directory, '--cwd', self.repo, '--carry-from', source, *options, code=code)
        return directory, result

    def test_carry_from_imports_rejected_held_and_decisions(self):
        source = self.carry_source()
        self.assertFalse((self.run / 'carried.json').exists())
        (self.repo / 'a.txt').write_text('changed after archive\n')
        requested = self.repo / 'subdir'
        requested.mkdir()
        directory = self.root / 'next-run'
        result = self.call('init', directory, '--cwd', requested,
                           '--carry-from', Path('..') / source.relative_to(self.repo))
        self.assertNotIn('carried', self.read_json(directory / 'run.json'))
        self.assertEqual(result['carried'], {
            'from': self.run.name, 'rejected': 2, 'onHold': 1, 'unresolvedNotCarried': 1, 'decisions': 2,
            'skipped': {'outOfScope': 0, 'missing': 0, 'generation': 0, 'changed': 0}})
        carried = self.read_json(directory / 'carried.json')
        self.assertEqual((carried['version'], carried['from'], carried['tree'], carried['unresolvedNotCarried']),
                         (1, self.run.name, self.read_json(source / 'carry-meta.json')['tree'], 1))
        self.assertEqual([(i['id'], i['originalId'], i['status'], i['file'], i['generation'], i['changed'])
                          for i in carried['findings']],
                         [('P1', 'F1', 'rejected', 'a.txt', 1, True), ('P2', 'F2', 'rejected', 'b.txt', 1, False),
                          ('P3', 'F3', 'on_hold', 'c.txt', 1, False)])
        self.assertEqual(carried['findings'][0]['reason'], '誤検知')
        decisions = self.read_json(directory / 'decisions.json')['decisions']
        self.assertEqual([(d['type'], d['body'], d['sources']) for d in decisions],
                         [('policy', '表示文言は各解析器が出す', ['carried']),
                          ('triage', '別の変更で扱う指摘は保留する', ['carried'])])
        self.assertFalse(any('findingIds' in d and d['findingIds'] for d in decisions))
        self.assertEqual(self.read_json(directory / 'findings.json')['findings'], [])
        self.call('prompts', directory / 'iter-1')
        prompt = (directory / 'iter-1/claude.prompt.md').read_bytes()
        self.assertIn('## 異議を出してよい方針', prompt.decode())
        self.assertIn('出所: 前回の実行', prompt.decode())
        self.assertNotIn('再報告しない基準', prompt.decode())
        self.assertNotIn('\nP1 ', prompt.decode())
        self.assertIn('\nP2 b.txt:1 不備2 理由: 誤検知', prompt.decode())
        self.assertIn('\nP3 c.txt:1 不備3 理由: 別の変更で扱う', prompt.decode())
        # 写しの tree がなければ判定しない。
        meta = self.read_json(source / 'carry-meta.json')
        self.write_json(source / 'carry-meta.json', dict(meta, tree=None))
        directory, _ = self.carry(source, name='no-tree')
        self.assertEqual({i['changed'] for i in self.read_json(directory / 'carried.json')['findings']}, {None})
        self.write_json(source / 'carry-meta.json', dict(meta, tree='0' * 40))
        directory, _ = self.carry(source, name='unknown-tree')
        self.assertEqual({i['changed'] for i in self.read_json(directory / 'carried.json')['findings']}, {None})
        self.write_json(source / 'carry-meta.json', meta)
        # 常設と同じ内容は 1 件にまとめ、--no-standing-decisions でも出所なしの決定は取り込む。
        standing = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        self.write_json(standing, self.decision())
        self.addCleanup(standing.unlink, missing_ok=True)
        directory, _ = self.carry(source, name='merged')
        self.assertEqual([d['sources'] for d in self.read_json(directory / 'decisions.json')['decisions']],
                         [['user', 'carried'], ['carried']])
        directory, _ = self.carry(source, '--no-standing-decisions', name='no-standing')
        self.assertEqual([d['sources'] for d in self.read_json(directory / 'decisions.json')['decisions']],
                         [['carried'], ['carried']])
        # 範囲外・存在しないファイルの項目は取り込まない。
        directory, result = self.carry(source, '--path', 'a.txt', name='path-run')
        self.assertEqual(result['carried']['skipped']['outOfScope'], 2)
        self.assertEqual([i['file'] for i in self.read_json(directory / 'carried.json')['findings']], ['a.txt'])
        (self.repo / 'a.txt').unlink()
        _, result = self.carry(source, name='missing-run')
        self.assertEqual(result['carried']['skipped']['missing'], 1)
        (self.repo / 'a.txt').symlink_to('absent')
        _, result = self.carry(source, name='broken-link-run')
        self.assertEqual(result['carried']['skipped']['missing'], 0)
        self.assertEqual(result['carried']['rejected'], 2)

    def test_carry_from_rejects_other_sources_without_leaving_state(self):
        source = self.carry_source()
        meta = self.read_json(source / 'carry-meta.json')

        def rejected(message, path=source):
            directory = self.root / 'next-run'
            try:
                self.call('init', directory, '--cwd', self.repo, '--carry-from', path, code=1, timeout=5)
                self.assertIn(message, self.last_stderr)
                self.assertEqual(sorted(p.name for p in directory.iterdir()), ['.mr.lock'])
            finally:
                if directory.exists():
                    shutil.rmtree(directory)
        meta_error = f'{source / "carry-meta.json"}: invalid carry source'
        for changes, message in (({'cwd': '/elsewhere'}, f'{source}: carry source is for another repository'),
                                 ({'branch': 'other'}, f'{source}: carry source is for another branch'),
                                 ({'branch': None}, f'{source}: carry requires a branch'),
                                 ({'version': 2}, meta_error), ({'version': True}, meta_error),
                                 ({'reviewId': 'other-review'}, meta_error), ({'reviewId': 1}, meta_error),
                                 ({'cwd': None}, meta_error), ({'branch': 1}, meta_error),
                                 ({'tree': []}, meta_error), ({'tree': 'abc'}, meta_error),
                                 ({'carried': 0}, meta_error), ({'carried': None}, meta_error),
                                 ({'carried': True}, meta_error), ({'ledger': {}}, meta_error),
                                 ({'ledger': dict(meta['ledger'], rejected=1)}, meta_error),
                                 ({'ledger': dict(meta['ledger'], on_hold=True)}, meta_error)):
            with self.subTest(changes=changes):
                self.write_json(source / 'carry-meta.json', dict(meta, **changes))
                rejected(message)
        for key in ('version', 'reviewId', 'cwd', 'branch', 'tree', 'ledger'):
            with self.subTest(missing_key=key):
                self.write_json(source / 'carry-meta.json', {k: v for k, v in meta.items() if k != key})
                rejected(meta_error)
        carried = self.write_empty_carried()
        shutil.copyfile(carried, source / 'carried.json')
        carried.unlink()
        self.write_json(source / 'carry-meta.json', dict(meta, carried=False))
        rejected(meta_error)
        (source / 'carried.json').unlink()
        self.write_json(source / 'carry-meta.json', meta)
        self.git('checkout', '-q', '--detach')
        rejected('carry requires a branch')
        self.git('checkout', '-q', 'main')
        for name, contents in (('findings.json', '{'), ('decisions.json', '{'), ('carried.json', '{}')):
            with self.subTest(invalid_file=name):
                path = source / name
                original = path.read_bytes() if path.exists() else None
                if name == 'carried.json':
                    self.write_json(source / 'carry-meta.json', dict(meta, carried=True))
                path.write_text(contents)
                rejected(f'{path}: ')
                self.write_json(source / 'carry-meta.json', meta)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        (source / 'carry-meta.json').unlink()
        rejected('carry-meta.json: ')
        self.write_json(source / 'carry-meta.json', meta)
        for name in ('carry-meta.json', 'findings.json', 'decisions.json', 'carried.json'):
            for kind in ('link', 'directory', 'fifo'):
                with self.subTest(file=name, kind=kind):
                    path = source / name
                    outside = self.root / ('original-' + name)
                    if path.exists():
                        path.rename(outside)
                    if kind == 'link':
                        path.symlink_to(outside)
                    elif kind == 'directory':
                        path.mkdir()
                    else:
                        os.mkfifo(path)
                    rejected(f'{path}: carry source file must be a regular file')
                    if kind == 'directory':
                        path.rmdir()
                    else:
                        path.unlink()
                    if outside.exists():
                        outside.rename(path)
        link = source.parent / 'link'
        link.symlink_to(source, target_is_directory=True)
        directory, _ = self.carry(link, code=1, name='linked')
        self.assertIn('carry source must be a directory', self.last_stderr)
        # 取り込むと決定事項の上限を超えるなら、--carry-from を外せば始められると示す。
        standing = Path(self.env['XDG_CONFIG_HOME']) / 'multi-review/decisions.json'
        # 常設の決定だけで上限ちょうどにし、引き継いだ決定を足すと超えることを確かめる。
        item = self.decision()
        value = {'decisions': [dict(item, id='D1', iteration=1, sources=['user'])]}
        size = len(mr.decisions_markdown(value, field='問題').encode('utf-8'))
        self.write_json(standing, dict(item, body=item['body'] + 'x' * (mr.DECISIONS_MAX_BYTES - size)))
        self.addCleanup(standing.unlink, missing_ok=True)
        self.call('init', self.root / 'standing-only', '--cwd', self.repo)
        (self.repo / 'a.txt').write_text('new before decision limit check\n')
        before = self.git('count-objects')
        rejected(f'{source / "decisions.json"}: decisions section is', source.relative_to(self.repo))
        self.assertIn('remove --carry-from', self.last_stderr)
        self.assertEqual(self.git('count-objects'), before)
        standing.unlink()
        # 非 git の対象では受け付けない。
        plain = self.root / 'plain'
        plain.mkdir()
        directory = self.root / 'plain-run'
        self.call('init', directory, '--cwd', plain, '--path', '.', '--carry-from', source, code=1)
        self.assertIn('carry requires a git target', self.last_stderr)

    def test_carry_from_requires_matching_archive_digests(self):
        source = self.carry_source()
        self.write_empty_carried()
        self.call('archive', self.run, '--to', source)
        meta_path = source / 'carry-meta.json'
        meta = self.read_json(meta_path)
        digests = meta['digests']

        def rejected():
            directory, _ = self.carry(source, code=1)
            self.assertIn(f'{meta_path}: invalid carry source', self.last_stderr)
            self.assertEqual([p.name for p in directory.iterdir()], ['.mr.lock'])

        for name in ('findings.json', 'decisions.json', 'carried.json'):
            with self.subTest(file=name):
                path = source / name
                original = path.read_bytes()
                path.write_bytes(original.replace(b' ', b'\t', 1))
                rejected()
                path.write_bytes(original)
        carried = source / 'carried.json'
        original = carried.read_bytes()
        carried.unlink()
        self.write_json(meta_path, dict(meta, carried=False))
        rejected()
        carried.write_bytes(original)

        for invalid in (None, [], {}, dict(digests, **{'extra.json': '0' * 64}),
                        {name: value for name, value in digests.items() if name != 'carried.json'},
                        *(dict(digests, **{'findings.json': value})
                          for value in (0, '', 'a' * 63, 'a' * 65, 'g' * 64))):
            with self.subTest(digests=invalid):
                self.write_json(meta_path, dict(meta, digests=invalid))
                rejected()
    def test_carry_from_accepts_legacy_metadata_without_carried_and_digests(self):
        source = self.carry_source()
        meta_path = source / 'carry-meta.json'
        meta = self.read_json(meta_path)
        del meta['carried'], meta['digests']
        self.write_json(meta_path, meta)
        _, result = self.carry(source)
        self.assertEqual(result['carried']['rejected'], 2)
        shutil.copyfile(self.write_empty_carried(), source / 'carried.json')
        self.carry(source, code=1, name='legacy-with-unlisted-carried')
        self.assertIn(f'{meta_path}: invalid carry source', self.last_stderr)

    def test_carry_from_rejects_carried_metadata_without_digests(self):
        source = self.carry_source()
        meta_path = source / 'carry-meta.json'
        meta = self.read_json(meta_path)
        for carried in (False, True):
            with self.subTest(carried=carried):
                if carried:
                    self.write_empty_carried()
                    self.call('archive', self.run, '--to', source)
                    meta = self.read_json(meta_path)
                self.assertIs(meta['carried'], carried)
                del meta['digests']
                self.write_json(meta_path, meta)
                directory, _ = self.carry(source, code=1, name=f'missing-digests-{carried}')
                self.assertIn(f'{meta_path}: invalid carry source', self.last_stderr)
                self.assertEqual([p.name for p in directory.iterdir()], ['.mr.lock'])

    def test_carry_from_generations(self):
        source = self.carry_source()
        for generation in (2, 3):
            directory, _ = self.carry(source, name=f'run-{generation}')
            self.assertEqual([(d['body'], d['sources']) for d in self.read_json(directory / 'decisions.json')['decisions']],
                             [('表示文言は各解析器が出す', ['carried']), ('別の変更で扱う指摘は保留する', ['carried'])])
            self.call('snapshot', directory / 'iter-1')
            (self.repo / 'unrelated.txt').write_text(f'fixed in run-{generation}\n')
            self.call('fixdiff', directory / 'iter-1')
            target = self.archive_dir(f'2026010{generation}-000000')
            self.call('archive', directory, '--to', target)
            self.assertTrue((target / 'carried.json').is_file())
            source = target
        directory, result = self.carry(source, name='run-4')
        carried = self.read_json(directory / 'carried.json')
        meta = self.read_json(source / 'carry-meta.json')
        self.assertIsNotNone(meta['tree'])
        self.assertEqual((carried['from'], carried['tree']), (meta['reviewId'], meta['tree']))
        # 前回の台帳は空なので、初回の実行 ID を持つ 3 世代目の項目だけが残る。
        self.assertEqual([(i['id'], i['reviewId'], i['originalId'], i['generation']) for i in carried['findings']],
                         [('P1', self.run.name, 'F1', 3), ('P2', self.run.name, 'F2', 3), ('P3', self.run.name, 'F3', 3)])
        target = self.archive_dir('20260104-000000')
        self.call('archive', directory, '--to', target)
        directory, result = self.carry(target, name='run-5')
        self.assertEqual(result['carried']['skipped']['generation'], 3)
        self.assertEqual(self.read_json(directory / 'carried.json')['skipped']['generation'], 3)
        self.assertEqual((result['carried']['rejected'], result['carried']['onHold']), (0, 0))

    def test_carry_from_skips_changed_and_unknown_findings_from_earlier_generations(self):
        source = self.carry_source()
        (self.repo / 'a.txt').write_text('changed after archive\n')
        (self.repo / 'd.txt').write_text('new file\n')
        directory, _ = self.carry(source)
        path = directory / 'carried.json'
        value = self.read_json(path)
        self.assertIs(value['findings'][0]['changed'], True)
        value['findings'][1]['changed'] = None
        # changed 件数がない旧版の写しも読み込む。
        del value['skipped']['changed']
        self.write_json(path, value)
        incoming = self.root / 'new-finding.json'
        self.write_json(incoming, self.finding(file='d.txt', line=1))
        ids = self.call('ledger', directory, 'add', '--input', incoming)['ids']
        self.call('ledger', directory, 'reject', *ids, '--reason', '今回の却下')
        self.call('snapshot', directory / 'iter-1')
        self.call('fixdiff', directory / 'iter-1')
        target = self.archive_dir('previous-generation')
        self.call('archive', directory, '--to', target)
        next_run, result = self.carry(target, name='next-generation')
        carried = self.read_json(next_run / 'carried.json')
        self.assertEqual(result['carried']['skipped']['changed'], 2)
        self.assertEqual(carried['skipped'], result['carried']['skipped'])
        self.assertEqual({(item['file'], item['generation'], item['changed']) for item in carried['findings']},
                         {('c.txt', 2, False), ('d.txt', 1, False)})

    def test_carry_from_init_save_failures(self):
        source = self.carry_source()
        for name in ('decisions.json', 'carried.json'):
            with self.subTest(name=name):
                directory = self.root / 'failed-run'
                self.fail_replacement(directory / name, 'init', directory, '--cwd', self.repo, '--carry-from', source)
                self.assertEqual([path.name for path in directory.iterdir()], ['.mr.lock'])
                shutil.rmtree(directory)

    def test_carry_from_init_continues_after_first_rollback_failure(self):
        source = self.carry_source()
        directory = self.root / 'failed-run'
        directory.mkdir()
        backup = directory / 'ledger.md'
        backup.write_text('前の台帳\n')
        self.fail_replacement_and_rollback(directory / 'carried.json', directory / 'run.json',
                                           'init', directory, '--cwd', self.repo, '--carry-from', source)
        self.assertEqual({path.name for path in directory.iterdir()}, {'.mr.lock', 'run.json', 'ledger.md'})
        self.assertEqual(backup.read_text(), '前の台帳\n')

    def test_carry_from_init_reports_directory_rollback_failure(self):
        source = self.carry_source()
        directory = self.root / 'failed-run'
        self.fail_replacement_and_rollback(directory / 'carried.json', directory / 'iter-1',
                                           'init', directory, '--cwd', self.repo, '--carry-from', source)
        self.assertEqual({path.name for path in directory.iterdir()}, {'.mr.lock', 'iter-1'})
        self.assertEqual(list((directory / 'iter-1').iterdir()), [])

    def test_init_rejects_leftover_carried_state(self):
        source = self.carry_source()
        directory = self.root / 'interrupted-run'
        directory.mkdir()
        stale = directory / 'carried.json'
        for kind in ('file', 'dangling link'):
            if kind == 'file':
                stale.write_text('{}')
            else:
                stale.symlink_to(self.root / 'absent')
            for options in ((), ('--carry-from', source)):
                with self.subTest(kind=kind, options=options):
                    self.call('init', directory, '--cwd', self.repo, *options, code=1)
                    self.assertIn('review already initialized', self.last_stderr)
                    self.assertEqual({p.name for p in directory.iterdir()}, {'carried.json', '.mr.lock'})
            stale.unlink()
        backup = directory / 'ledger.md'
        os.mkfifo(backup)
        (self.repo / 'a.txt').write_text('new after archive\n')
        before = self.git('count-objects')
        self.call('init', directory, '--cwd', self.repo, '--carry-from', source, code=1, timeout=5)
        self.assertIn(f'{backup}: review state file must be a regular file', self.last_stderr)
        self.assertEqual({p.name for p in directory.iterdir()}, {'ledger.md', '.mr.lock'})
        self.assertEqual(self.git('count-objects'), before)

    def test_carry_from_validates_items_for_init_and_archive(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        carried = self.read_json(directory / 'carried.json')
        first, second, _ = carried['findings']
        cases = {
            'duplicate id': [first, dict(second, id=first['id'])],
            'duplicate origin': [first, dict(first, id=second['id'])],
            'generation above limit': [dict(first, generation=4)],
            'boolean generation': [dict(first, generation=True)],
            'fixed': [dict(first, status='fixed')],
            'changed string': [dict(first, changed='false')],
            'changed number': [dict(first, changed=1)],
            'missing key': [{key: val for key, val in first.items() if key != 'reason'}],
            'extra key': [dict(first, extra=None)],
        }
        target = self.archive_dir('validated')
        meta = source / 'carry-meta.json'
        self.write_json(meta, dict(self.read_json(meta), carried=True))
        skipped = carried['skipped']
        invalid_states = [
            ('boolean version', dict(carried, version=True)),
            ('missing skipped key', dict(carried, skipped={k: v for k, v in skipped.items() if k != 'generation'})),
            ('extra skipped key', dict(carried, skipped=dict(skipped, extra=0))),
            ('negative changed count', dict(carried, skipped=dict(skipped, changed=-1))),
        ]
        for name, invalid, message in [
                *((name, dict(carried, findings=items), 'invalid carried finding') for name, items in cases.items()),
                *((name, state, 'invalid carried findings') for name, state in invalid_states)]:
            with self.subTest(name=name):
                path = directory / 'carried.json'
                self.write_json(path, invalid)
                self.call('archive', directory, '--to', target, code=1)
                self.assertIn(f'{path}: {message}\n', self.last_stderr)
                self.assertFalse(target.exists())
                path = source / 'carried.json'
                self.write_json(path, invalid)
                failed, _ = self.carry(source, code=1, name='failed-run')
                self.assertIn(f'{path}: {message}\n', self.last_stderr)
                self.assertEqual([p.name for p in failed.iterdir()], ['.mr.lock'])
        reordered = dict(carried, findings=[dict(reversed(list(i.items()))) for i in carried['findings']])
        self.write_json(directory / 'carried.json', reordered)
        self.call('archive', directory, '--to', target)
        accepted, _ = self.carry(target, name='reordered-run')
        self.assertEqual(len(self.read_json(accepted / 'carried.json')['findings']), 3)

    def test_carry_from_rejects_a_carried_finding_with_the_source_review_id(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        carried = self.read_json(directory / 'carried.json')
        first = carried['findings'][0]
        for original_id, generation in ((first['originalId'], 1), ('F10', 3)):
            with self.subTest(original_id=original_id, generation=generation):
                carried['findings'] = [dict(first, originalId=original_id, generation=generation)]
                self.write_json(self.run / 'carried.json', carried)
                self.call('archive', self.run, '--to', source)
                failed, _ = self.carry(source, code=1, name=f'colliding-run-{generation}')
                self.assertIn('carry source review id collides with a carried finding', self.last_stderr)
                self.assertIn('different review directory name', self.last_stderr)
                self.assertEqual([path.name for path in failed.iterdir()], ['.mr.lock'])

    def test_carry_from_preserves_file_spelling_and_uses_normalized_scope(self):
        source = self.carry_source()
        self.add(file='./a.txt', line=1)
        self.add(file='../x', line=1)
        self.call('ledger', self.run, 'reject', 'F7', 'F8', '--reason', '誤検知')
        (self.root / 'x').write_text('outside\n')
        self.call('archive', self.run, '--to', source)
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    (self.repo / 'a.txt').write_text('changed after archive\n')
                directory, result = self.carry(source, '--path', 'a.txt', name=f'path-{changed}')
                self.assertEqual(result['carried']['skipped']['outOfScope'], 3)
                findings = self.read_json(directory / 'carried.json')['findings']
                self.assertEqual([(i['file'], i['changed']) for i in findings],
                                 [('a.txt', changed), ('./a.txt', changed)])

    def test_carry_from_compares_other_files_and_preserves_unknown(self):
        source = self.carry_source()
        for file, problem in [
                (str(self.repo / 'a.txt'), '同じ不備（他: sub/../b.txt:1、unknown.txt:1）'),
                ('sub/../c.txt', '別の不備（他: unknown.txt:1）')]:
            ids = self.add(file=file, line=1, problem=problem)['ids']
            self.call('ledger', self.run, 'reject', *ids, '--reason', '誤検知')
        self.call('archive', self.run, '--to', source)
        (self.repo / 'b.txt').write_text('changed after archive\n')
        directory, _ = self.carry(source)
        findings = self.read_json(directory / 'carried.json')['findings']
        self.assertEqual([(item['file'], item['changed']) for item in findings if item['originalId'] in ('F7', 'F8')],
                         [(str(self.repo / 'a.txt'), True), ('sub/../c.txt', None)])

    def test_carry_from_merges_origins_and_orders_ids(self):
        source = self.carry_source()
        directory, _ = self.carry(source)
        carried = self.read_json(directory / 'carried.json')
        untouched = carried['findings'][1]
        carried['findings'] = [
            dict(untouched, id='P1', reviewId='z-review', originalId='F1'),
            dict(untouched, id='P2', reviewId='a-review', originalId='F10'),
            dict(untouched, id='P3', reviewId='a-review', originalId='F2', reason='過去の理由'),
        ]
        self.write_json(self.run / 'carried.json', carried)
        (self.repo / 'new.txt').write_text('new\n')
        self.add(file='new.txt', line=1)
        self.call('ledger', self.run, 'reject', 'F7', '--reason', '写しの木にない')
        self.call('archive', self.run, '--to', source)
        directory, _ = self.carry(source, name='merged-origins')
        findings = self.read_json(directory / 'carried.json')['findings']
        self.assertEqual([(i['id'], i['reviewId'], i['originalId']) for i in findings],
                         [('P1', 'a-review', 'F2'), ('P2', 'a-review', 'F10')]
                         + [(f'P{n}', self.run.name, f'F{i}') for n, i in enumerate((1, 2, 3, 7), 3)]
                         + [('P7', 'z-review', 'F1')])
        self.assertEqual((findings[0]['reason'], findings[0]['generation']), ('過去の理由', 2))
        self.assertIsNone(findings[5]['changed'])

    def test_carry_from_without_findings_does_not_write_git_objects(self):
        source = self.carry_source()
        self.assertIsNotNone(self.read_json(source / 'carry-meta.json')['tree'])
        (self.repo / 'new.txt').write_text('new content absent from the object database\n')
        before = set(self.git('cat-file', '--batch-all-objects', '--batch-check').splitlines())
        _, result = self.carry(source, '--path', 'new.txt')
        self.assertEqual((result['carried']['rejected'], result['carried']['onHold']), (0, 0))
        self.assertEqual(set(self.git('cat-file', '--batch-all-objects', '--batch-check').splitlines()), before)

    def test_full_lifecycle_with_fake_guard(self):
        self.repository()
        (self.repo / 'a.txt').write_text('initial review change\n')
        self.initialize('--roles', '', '--base-summary', '今回の変更')
        self.assertEqual(self.read_json(self.run / 'run.json')['diffBudget'], mr.DIFF_BUDGET)
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('fixed review change\n')
        self.call('fixdiff', self.iter)
        self.fake('jev-guard', """import json,sys
from pathlib import Path
if sys.argv[1:3]==['ledger','render']:
    ledger=json.loads(Path(sys.argv[sys.argv.index('--findings')+1]).read_text(encoding='utf-8'))
    Path(sys.argv[sys.argv.index('--out')+1]).write_text(str(len(ledger['findings'])))
else:
    assert sys.argv[sys.argv.index('--provider')+1]=='claude'
    assert sys.argv[sys.argv.index('--base-summary')+1]=='今回の変更'
    ledger=json.loads(Path(sys.argv[sys.argv.index('--findings')+1]).read_text(encoding='utf-8'))
    assert ledger['findings'][0]['fixedIteration']==1
    patch=Path(sys.argv[sys.argv.index('--diff')+1]).read_text(encoding='utf-8')
    assert '-initial review change' in patch and '-original' not in patch
    print(json.dumps({'verdict':'skippable','verdictId':'e2e','reviewPrompt':'確認',
      'findings':[{'id':'F1','resolved':True}], 'newRisk':{'value':False},'sections':[]}))
""")
        self.add(file='a.txt', line=1)
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'fix')
        result = self.call('gate', self.iter)
        self.assertEqual(result['verdict']['verdictId'], 'e2e')
        self.assertEqual(result['next'], 'caller_decision')
        self.assertFalse(result['overruleEligible'])

    def test_conflicting_profiles_and_relative_parent_target_are_rejected(self):
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        self.call('init', self.root / 'conflict', '--cwd', self.repo,
                  '--profile', 'default', '--profile', 'codex', code=2)
        self.assertIn('conflicting profiles', self.last_stderr)
        run = self.initialize('--path', 'a.txt', '--profile', 'codex', '--profile', 'codex')
        self.assertEqual(run['profile'], 'codex')
        outside = self.root / 'outside'
        outside.write_text('outside')
        self.call('init', self.root / 'parent-target', '--cwd', self.repo,
                  '--path', '../outside', code=1)
        self.assertEqual(self.last_stderr.strip(), 'target spans multiple roots')

    def test_gate_bad_optional_evidence_types_are_reported_not_traceback(self):
        self.ready_diff()
        for changes, reason in [({'rechecks': [None]}, 'invalid recheck evidence'),
                                ({'rechecks': 'bad'}, 'invalid rechecks'),
                                ({'findings': [{'id': 'F1', 'resolved': False, 'confidence': 'high'}]}, 'invalid confidence'),
                                ({'newRisk': {'value': True, 'probability': 'yes'}}, 'invalid probability')]:
            with self.subTest(changes=changes):
                self.fake_gate(self.verdict(**changes))
                result = self.call('gate', self.iter)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['next'], 'rereview')
        self.fake_gate(self.verdict(findings=[{'id': 'F1', 'resolved': True, 'confidence': None}]))
        self.assertEqual(self.call('gate', self.iter)['status'], 'evaluated')

    def test_ja_all_batches_fail_is_one_absent_reviewer(self):
        self.repository()
        (self.repo / 'ja.txt').write_text('日本語\n')
        self.ja_initialize()
        self.call('prompts', self.iter)
        self.fake_agy(ja="import sys\nprint('logging before google.Init',file=sys.stderr)\nprint('x'*" +
                  str(mr.STDERR_TAIL_CHARS + 1) + ",file=sys.stderr)\nprint('failure detail',file=sys.stderr)\nsys.exit(1)")
        self.call('review', self.iter)
        result = self.call('collect', self.iter)
        self.assertEqual(result['absent'], ['ja-review'])
        self.assertEqual(len(result['failedBatches']), 1)
        for attempt in result['failedBatches'][0]['attempts']:
            with self.subTest(attempt=attempt['number']):
                self.assertNotIn('logging before google.Init', attempt['stderrTail'])
                self.assertIn('failure detail', attempt['stderrTail'])
                self.assertEqual(len(attempt['stderrTail']), mr.STDERR_TAIL_CHARS)

    def test_new_prompts_invalidate_completed_reviews(self):
        self.changed_repository('--roles', '')
        self.call('prompts', self.iter)
        self.call('review', self.iter)
        self.call('collect', self.iter)
        saved = {path: path.read_bytes() for path in self.iter.rglob('*') if path.is_file()}
        for options, reason in [(('--roles', 'unknown'), 'unknown or repeated specialist role'),
                                (('--reconsider', 'F99'), 'unknown reconsider ID')]:
            with self.subTest(options=options):
                self.call('prompts', self.iter, *options, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertEqual({path: path.read_bytes() for path in self.iter.rglob('*') if path.is_file()}, saved)
        plan = self.read_json(self.iter / 'prompts.json')
        self.write_json(self.iter / 'prompts.json', dict(plan, reviewers=[]))
        self.call('review', self.iter, code=1)
        self.assertEqual(self.last_stderr.strip(), 'no reviewers')
        for name in ('review.json', 'collected.json', 'collected.md'):
            self.assertEqual((self.iter / name).read_bytes(), saved[self.iter / name])
        self.write_json(self.iter / 'prompts.json', plan)
        review = self.read_json(self.iter / 'review.json')
        self.write_json(self.iter / 'review.json', dict(review, reviewers=[]))
        self.call('collect', self.iter, code=1)
        self.assertEqual(self.last_stderr.strip(), 'no successful reviews')
        for name in ('collected.json', 'collected.md'):
            self.assertEqual((self.iter / name).read_bytes(), saved[self.iter / name])
        self.write_json(self.iter / 'review.json', review)
        self.call('review', self.iter)
        self.assertFalse((self.iter / 'collected.json').exists())
        self.assertFalse((self.iter / 'collected.md').exists())
        self.call('collect', self.iter)
        (self.repo / 'a.txt').write_text('new target\n')
        self.call('prompts', self.iter)
        self.call('collect', self.iter, code=1)
        self.assertIn('review.json', self.last_stderr)
        saved = {path: path.read_bytes() for path in self.iter.rglob('*') if path.is_file()}
        self.call('prompts', self.run / 'iter-2')
        self.call('prompts', self.iter, code=1)
        self.assertIn('invalid iteration transition', self.last_stderr)
        self.assertEqual({path: path.read_bytes() for path in self.iter.rglob('*') if path.is_file()}, saved)

    def test_ja_exact_byte_limit_and_one_byte_over(self):
        self.repository()
        file = self.repo / 'ja.txt'
        file.write_text('語\n')
        self.ja_initialize('--path', 'ja.txt')
        self.call('prompts', self.iter)
        prompt = self.iter / 'ja-review/batch-1.txt'
        overhead = prompt.stat().st_size
        file.write_text('語' + 'x' * (mr.JA_BATCH_LIMIT - overhead) + '\n')
        self.call('prompts', self.iter)
        self.assertEqual(prompt.stat().st_size, mr.JA_BATCH_LIMIT)
        self.assertTrue(self.call('review', self.iter)['success'])
        job = next(j for j in self.read_json(self.iter / 'review.json')['reviewers'] if j['source'] == 'ja-review')
        self.assertEqual(job['status'], 'success')
        file.write_text('語' + 'x' * (mr.JA_BATCH_LIMIT + 1 - overhead) + '\n')
        self.call('prompts', self.iter, code=1)
        self.assertIn('single ja line exceeds batch limit', self.last_stderr)
        self.assertFalse((self.iter / 'prompts.json').exists())

    def test_ja_small_files_cross_batch_limit_and_path_scope_uses_all_lines(self):
        self.repository()
        names = ['ja1.txt', 'ja2.txt', 'ja3.txt']
        for name in names:
            (self.repo / name).write_text('語' + 'x' * 40000 + '\n')
        self.ja_initialize('--path', '.')
        jobs = [j for j in self.call('prompts', self.iter)['reviewers'] if j['source'] == 'ja-review']
        self.assertEqual(len(jobs), 2)
        texts = [Path(job['prompt']).read_text() for job in jobs]
        for job in jobs:
            with self.subTest(prompt=job['prompt']):
                self.assertLessEqual(Path(job['prompt']).stat().st_size, mr.JA_BATCH_LIMIT)
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(''.join(texts).count('=== FILE: ' + name + '\n=== 指摘対象の行: 全行'), 1)

    def test_untracked_scope_ignores_user_status_configuration(self):
        self.repository()
        self.git('config', 'status.showUntrackedFiles', 'no')
        (self.repo / 'new.txt').write_text('new')
        self.assertEqual(self.initialize()['mode'], 'uncommitted')

    def test_rejected_inside_target_init_creates_nothing(self):
        self.repository()
        target = self.repo / 'review/new'
        self.call('init', target, '--cwd', self.repo, code=1)
        self.assertIn('review directory must be outside target', self.last_stderr)
        self.assertFalse((self.repo / 'review').exists())

    def test_unknown_line_marker_updates_and_fallback_contract(self):
        self.add(line='-', problem='不備\n  次行')
        patch = self.root / 'patch.json'
        self.write_json(patch, {'problem': '［行なし］不備'})
        for number in range(2):
            with self.subTest(number=number):
                self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        self.assertEqual(self.read_json(self.run / 'findings.json')['findings'][0]['problem'], '［行なし］不備')
        self.write_json(patch, {'line': 7})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        self.assertEqual(self.read_json(self.run / 'findings.json')['findings'][0]['problem'], '不備')
        text = (self.run / 'ledger.md').read_text(encoding='utf-8')
        self.assertTrue(text.startswith('# 台帳\n'))
        self.assertIn('ID: F1 | 重要度: 中 | 出所: codex-general | ファイル: 日本語.py:7 | 問題: 不備', text)
        self.assertEqual([line for line in text.split('\n') if line.startswith('## ')],
                         ['## 未解決', '## 修正済み', '## 保留', '## 却下'])
        self.assertEqual(text.count('\nなし'), 3)
        self.write_json(patch, {'problem': '［行なし］実在行'})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        self.write_json(patch, {'severity': '低'})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        self.assertEqual(self.read_json(self.run / 'findings.json')['findings'][0]['line'], 7)
        self.write_json(patch, {'line': '-'})
        self.call('ledger', self.run, 'update', 'F1', '--input', patch)
        item = self.read_json(self.run / 'findings.json')['findings'][0]
        self.assertEqual(item['line'], 1)
        self.assertEqual(item['problem'], '［行なし］実在行')
        original = (self.run / 'findings.json').read_bytes()
        for line in (0, -1, True, 1.5, '3', [], {}):
            with self.subTest(line=line):
                self.write_json(patch, {'line': line})
                self.call('ledger', self.run, 'update', 'F1', '--input', patch, code=1)
                self.assertIn('line must be a positive integer', self.last_stderr)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_repeated_after_check_preserves_completion(self):
        self.ready_diff()
        self.call('fixdiff', self.iter, '--after-check')
        before = (self.iter / 'fixdiff.json').read_bytes()
        self.call('fixdiff', self.iter, '--after-check', code=1)
        self.assertIn('after-check already completed', self.last_stderr)
        self.assertEqual((self.iter / 'fixdiff.json').read_bytes(), before)
        snapshot = (self.iter / 'snapshot.tree').read_bytes()
        task = self.root / 'task'
        task.write_text('再修正')
        self.call('task', self.iter, '--input', task)
        (self.repo / 'a.txt').write_text('second fix\n')
        self.call('fixdiff', self.iter)
        self.call('fixdiff', self.iter, '--after-check')
        self.assertIn('+second fix', (self.iter / 'fix.diff').read_text())
        self.assertEqual((self.iter / 'snapshot.tree').read_bytes(), snapshot)
        before = (self.iter / 'fixdiff.json').read_bytes()
        self.call('fixdiff', self.iter, code=1)
        self.assertIn('after-check already completed', self.last_stderr)
        self.call('fixdiff', self.iter, '--after-check', code=1)
        self.assertEqual((self.iter / 'fixdiff.json').read_bytes(), before)
        self.assertIn('after-check already completed', self.last_stderr)

    def test_copy_links_compare_link_values_without_following(self):
        self.repository()
        target = self.root / 'secret'
        target.write_text('secret before')
        for name, value in [('absolute', str(target)), ('relative', 'a.txt'), ('directory', '.')]:
            (self.repo / name).symlink_to(value)
        self.use_copy_mode(['absolute', 'relative', 'directory'])
        self.call('snapshot', self.iter)
        target.write_text('secret after')
        (self.repo / 'a.txt').write_text('changed target')
        self.assertTrue(self.call('fixdiff', self.iter)['empty'])
        (self.repo / 'absolute').unlink()
        (self.repo / 'absolute').symlink_to('new-target')
        self.assertFalse(self.call('fixdiff', self.iter)['empty'])
        patch = (self.iter / 'fix.diff').read_text(encoding='utf-8')
        self.assertIn('+new-target', patch)
        (self.repo / 'relative').unlink()
        self.call('fixdiff', self.iter)
        patch = (self.iter / 'fix.diff').read_text()
        self.assertIn('diff --git a/relative b/relative\ndeleted file mode 120000\n', patch)
        self.assertNotIn('new mode 100644', patch)
        self.assertNotIn('secret before', patch)
        self.assertNotIn('secret after', patch)

    def test_path_rereview_never_embeds_outside_paths_or_link_content(self):
        self.repository()
        (self.repo / 'inside').mkdir()
        (self.repo / 'inside/a.txt').write_text('指定本文')
        (self.repo / 'private').write_text('OUTSIDE_SECRET')
        outside = self.root / 'secret'
        outside.write_text('LINK_SECRET')
        (self.repo / 'inside/link').symlink_to(outside)
        self.initialize('--path', 'inside', '--roles', '')
        self.call('prompts', self.iter)
        second = self.run / 'iter-2'
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('指定本文', text)
        self.assertIn('[リンク]', text)
        self.assertNotIn('OUTSIDE_SECRET', text)
        self.assertNotIn('LINK_SECRET', text)

    def test_hunk_body_resembling_headers_keeps_line_numbers(self):
        patch = '--- a/a.py\n+++ b/a.py\n@@ -10,2 +10,2 @@\n--- SQL\n+++ x\n-old\n+new\n'
        result = self.collection_fixture(self.report(16), patch)
        self.assertTrue(result['findings'][0]['nearPreviousFix'])
        self.assertFalse(self.collection_fixture(self.report(17), patch)['findings'][0]['nearPreviousFix'])

    def test_ja_untracked_hunk_text_non_utf8_and_deleted_lines(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n残す\n')
        self.git('commit', '-am', 'ja')
        (self.repo / 'a.txt').write_text('残す\n')
        (self.repo / 'new.txt').write_text('@@ arbitrary text\n日本語\n- 箇条書き\n')
        (self.repo / 'latin.txt').write_bytes(b'\xe9')
        self.ja_initialize()
        self.call('prompts', self.iter)
        text = (self.iter / 'ja-review/batch-1.txt').read_text(encoding='utf-8')
        self.assertIn('=== FILE: new.txt\n=== 指摘対象の行: 全行', text)
        self.assertNotIn('=== FILE: a.txt', text)
        self.assertNotIn('latin.txt', text)

    def test_ja_generated_exclusions_and_ordinary_lock_substrings(self):
        self.repository()
        names = ['block.py', 'clock.ts', 'deadlock.md', 'a.min.html', 'package-lock.json', 'x.lock', 'build/a.txt']
        for name in names:
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('日本語\n')
        self.ja_initialize()
        self.call('prompts', self.iter)
        text = (self.iter / 'ja-review/batch-1.txt').read_text(encoding='utf-8')
        for name in names[:3]:
            with self.subTest(name=name):
                self.assertIn('=== FILE: ' + name, text)
        for name in names[3:]:
            with self.subTest(name=name):
                self.assertNotIn('=== FILE: ' + name, text)

    def test_prefaced_empty_report_and_range_location(self):
        self.assertEqual(self.collection_fixture('確認しました\n問題なし\n### highlights\n### lowercase\n以上')['findings'], [])
        result = self.collection_fixture(self.report('10-12') + '\n### まとめ\n確認済み')
        self.assertEqual(result['findings'][0]['line'], 10)

    def test_gate_bad_diff_aborts_and_collect_preserves_both_artifacts(self):
        self.ready_diff()
        (self.iter / 'fix.diff').write_text('tampered')
        self.assertEqual(self.call('gate', self.iter)['next'], 'abort')
        self.call('fixdiff', self.iter)
        self.collection_fixture('問題なし')
        saved = [(self.run / 'iter-2' / name).read_bytes() for name in ('collected.json', 'collected.md')]
        (self.run / 'iter-2' / 'review.json').unlink()
        self.call('collect', self.run / 'iter-2', code=1)
        self.assertIn('review.json', self.last_stderr)
        self.assertEqual([(self.run / 'iter-2' / name).read_bytes() for name in ('collected.json', 'collected.md')], saved)

    def test_readme_mentions_stats_and_standing_decisions(self):
        readme = (CLI.parent.parent / 'README.md').read_text(encoding='utf-8')
        for text in ('${XDG_DATA_HOME:-$HOME/.local/share}/multi-review/runs.jsonl',
                     'MR_NO_STATS=1', '${XDG_CONFIG_HOME:-$HOME/.config}/multi-review/decisions.json',
                     '[実行仕様](references/execution.md)'):
            with self.subTest(readme=text):
                self.assertIn(text, readme)
        stats = re.search(r'`(\$\{XDG_DATA_HOME[^`]+)`', readme)[1]
        self.assertEqual(stats.replace('${XDG_DATA_HOME:-$HOME/.local/share}', self.env['XDG_DATA_HOME']),
                         self.stats_gate()['statsPath'])
        config = re.search(r'`(\$\{XDG_CONFIG_HOME[^`]+)`', readme)[1]
        path = Path(config.replace('${XDG_CONFIG_HOME:-$HOME/.config}', self.env['XDG_CONFIG_HOME']))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(path.unlink, missing_ok=True)
        self.write_json(path, self.decision())
        result = self.call('init', self.root / 'documented-config', '--cwd', self.repo, '--path', '.')
        self.assertEqual(result['standingDecisions']['sources'][0]['path'], str(path))
        self.env['MR_NO_STATS'] = '1'
        count = len(self.stats_rows())
        self.assertNotIn('statsPath', self.stats_gate())
        self.assertEqual(len(self.stats_rows()), count)

    def test_documented_defaults_match_init_and_batch_limit(self):
        run = self.read_json(self.run / 'run.json')
        docs = (CLI.parent.parent / 'references/execution.md').read_text(encoding='utf-8')
        for key, pattern in [('diffBudget', r'`diffBudget` の既定は(\d+) bytes'),
                             ('timeout', r'`timeout` は(\d+)秒'),
                             ('jaTimeout', r'`jaTimeout` は(\d+)秒')]:
            with self.subTest(key=key):
                self.assertEqual(int(re.search(pattern, docs)[1]), run[key])
        self.assertEqual(int(re.search(r'(\d+) bytes 以下の引数バッチ', docs)[1]), mr.JA_BATCH_LIMIT)
        self.assertEqual(float(re.search(r'`--min-confidence ([0-9.]+)`', docs)[1]), mr.GATE_MIN_CONFIDENCE)
        self.assertEqual(int(re.search(r'節全体の上限は(\d+) bytes', docs)[1]), mr.DECISIONS_MAX_BYTES)
        self.assertEqual(int(re.search(r'確認レビューは1実行Rで最大(\d+)回', docs)[1]), 2)
        self.add()
        self.call('ledger', self.run, 'reject', 'F1', '--reason', '却下')
        self.add_decisions(self.decision(findingIds=['F1']))
        carried_path, carried = self.write_carried_pair()
        carried['findings'][0]['changed'] = None
        self.write_json(carried_path, carried)
        plan = self.call('prompts', self.iter, '--confirm')
        confirm_docs = docs.split('## 確認レビュー（Step 7）', 1)[1].split('\n## ', 1)[0]
        carry_docs = docs.split('## 引き継ぎ `mr init --carry-from`（Step 2）', 1)[1].split('\n## ', 1)[0]
        self.assertIn(mr.CONFIRM_REJECTED_HEADING, confirm_docs)
        for job in plan['reviewers']:
            if not job['source'].endswith('-general'):
                self.assertIn('`' + job['source'].split('-', 1)[1] + '`', confirm_docs)
            text = Path(job['prompt']).read_text()
            section = text[text.index('## 異議を出してよい方針'):text.index('レビュー対象（')]
            heading, description, _ = section.split('\n\n', 2)
            self.assertIn(heading.removeprefix('## '), confirm_docs)
            self.assertIn(description, confirm_docs)
            for status in ('保留済み', '却下済み'):
                carried_heading = re.search(rf'^前回までの実行で{status}.*$', text, re.M)
                self.assertIsNotNone(carried_heading)
                self.assertIn('『' + carried_heading[0] + '』', carry_docs)
            note = re.search(r'^P1 .*前回の理由(（.+）)$', text, re.M)
            self.assertIsNotNone(note)
            self.assertIn('「' + note[1] + '」', carry_docs)
        carried['findings'][0]['reason'] += 'x' * 8192
        self.write_json(carried_path, carried)
        job = self.call('prompts', self.iter, '--confirm')['reviewers'][0]
        overflow = Path(job['prompt']).read_text().splitlines()[-1]
        self.assertIn('「' + overflow.replace(' 2 件', ' N 件') + '」', carry_docs)
        self.assertEqual(int(re.search(r'`--max-bytes` の既定は(\d+) bytes', docs)[1]), mr.INVENTORY_MAX_BYTES)
        self.assertEqual(int(re.search(r'値は(\d+)文字', docs)[1]), mr.INVENTORY_VALUE_CHARS)
        self.assertEqual(int(re.search(r'シグネチャ・名前は(\d+)文字', docs)[1]), mr.INVENTORY_SIGNATURE_CHARS)
        self.assertEqual(int(re.search(r'出現行は(\d+)行', docs)[1]), mr.INVENTORY_LOCATION_LINES)
        self.assertEqual(int(re.search(r'専用の(\d+)秒の時間制限', docs)[1]), mr.INVENTORY_TIMEOUT)
        self.assertEqual(int(re.search(r'指数の絶対値は(\d+)まで', docs)[1]), mr.INVENTORY_MAX_EXPONENT)
        match = re.search(r'全体の(\d+)分の(\d+)まで', docs)
        self.assertEqual(mr.Fraction(int(match[2]), int(match[1])), mr.INVENTORY_HEADER_SHARE)
        self.assertEqual(re.search(r'`--roles` 省略時は `([^`]+)`', docs)[1].split(','), run['roles'])
        skill = (CLI.parent.parent / 'SKILL.md').read_text(encoding='utf-8')
        for pattern, value in [(r'同時実行は最大(\d+)ジョブ', mr.MAX_PARALLEL),
                               (r'変更後番号±(\d+)', mr.NEAR_FIX_LINES),
                               (r'ledger render は(\d+)秒', mr.GUARD_TIMEOUT)]:
            self.assertEqual(int(re.search(pattern, docs)[1]), value)
        self.assertEqual(int(re.search(r'（(\d+)イテレーションの上限到達）', skill)[1]), mr.MAX_ITERATIONS)
        self.assertEqual(set(re.findall(r'`next: (\w+)`', skill)), set(mr.NEXT.values()))

    def test_copy_snapshot_includes_only_unresolved_all_positions(self):
        self.repository()
        for name in ('first', 'other', 'a,b.py', 'a、b.py', 'fixed', 'rejected'):
            (self.repo / name).write_text(name)
        self.add(file='first', problem='未解決（他: other:2, "a,b.py":3、"a、b.py":4）')
        self.add(file='fixed', problem='修正済み')
        self.add(file='rejected', problem='却下')
        self.add(file='missing', problem='存在しないファイル')
        self.call('ledger', self.run, 'fix', 'F2', '--iteration', 1, '--summary', 'fix')
        self.call('ledger', self.run, 'reject', 'F3', '--reason', '不要')
        self.use_copy_mode(['a.txt'])
        self.call('snapshot', self.iter)
        self.assertEqual(set((self.iter / 'snapshot.files').read_bytes().split(b'\0')),
                         {b'a.txt', b'first', b'other', b'a,b.py', 'a、b.py'.encode(), b''})

    def test_scope_rename_directory_and_nested_repository(self):
        self.repository()
        self.git('mv', 'a.txt', 'renamed.txt')
        self.call('prompts', self.iter, '--roles', '')
        self.assertEqual(self.read_json(self.iter / 'target.json')['files'], ['a.txt', 'renamed.txt'])
        folder = self.repo / 'folder'
        folder.mkdir()
        (folder / 'a.txt').write_text('nested')
        self.initialize('--path', 'folder', '--roles', '')
        self.call('prompts', self.iter)
        self.assertEqual(self.read_json(self.iter / 'target.json')['files'], ['folder/a.txt'])
        self.git('init', str(folder / 'nested'))
        (folder / 'nested/file').write_text('untracked nested')
        self.call('prompts', self.iter)
        self.assertIn('folder/nested/file', self.read_json(self.iter / 'target.json')['files'])
        self.use_copy_mode(['folder'])
        self.call('snapshot', self.iter)
        names = (self.iter / 'snapshot.files').read_bytes()
        self.assertIn(b'folder/nested/file\0', names)
        self.assertNotIn(b'.git/', names)

    def test_only_and_exclude_control_all_roles(self):
        self.repository()
        for options, excluded, sources in [
                (['--only', 'claude'], ['agy', 'codex', 'ja-review'], ['claude-general', 'claude-bug-hunt']),
                (['--only', 'claude', '--only', 'codex', '--exclude', 'claude'],
                 ['agy', 'claude', 'ja-review'], ['codex-general'])]:
            with self.subTest(options=options):
                run = self.initialize('--roles', 'bug-hunt', *options, '--path', 'a.txt')
                self.assertEqual(run['excluded'], excluded)
                jobs = self.call('prompts', self.iter)['reviewers']
                self.assertEqual([j['source'] for j in jobs], sources)

    def test_init_failure_can_be_retried_and_summary_describes_scope(self):
        (self.repo / 'a').write_text('a')
        self.run = self.root / 'new-review'
        self.fail_replacement(self.run / 'run.json', 'init', self.run, '--cwd', self.repo, '--path', 'a')
        self.assertFalse((self.run / 'findings.json').exists())
        self.fake('jev-guard', "raise SystemExit('render failed')")
        self.call('init', self.run, '--cwd', self.repo, '--path', 'a', code=1)
        self.assertIn('render failed', self.last_stderr)
        self.assertFalse((self.run / 'run.json').exists())
        self.assertFalse((self.run / 'findings.json').exists())
        (self.bin / 'jev-guard').unlink()
        run = self.call('init', self.run, '--cwd', self.repo, '--path', 'a')
        self.assertIn('a; 1 files', run['baseSummary'])
        (self.repo / 'a').unlink()
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        run = self.initialize()
        self.assertEqual(run['baseSummary'], 'uncommitted: main, HEAD; 1 files')
        self.git('checkout', '--detach')
        run = self.initialize()
        self.assertEqual(run['baseSummary'], 'uncommitted: detached HEAD, HEAD; 1 files')

    def test_no_head_path_rereview_includes_new_changes(self):
        self.repository(commit=False)
        self.initialize('--path', 'a.txt', '--roles', '')
        self.call('prompts', self.iter)
        self.assertNotIn('=== FILE:', (self.iter / 'claude.prompt.md').read_text(encoding='utf-8'))
        (self.repo / 'new').write_text('added after review')
        self.git('add', 'new')
        (self.repo / 'other').write_text('untracked after review')
        second = self.run / 'iter-2'
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('added after review', text)
        self.assertIn('untracked after review', text)
        self.assertEqual(self.read_json(second / 'target.json')['files'], ['a.txt', 'new', 'other'])
        self.fail_tree_generation()
        self.assertEqual(self.call('snapshot', second)['mode'], 'copy')
        self.assertEqual(set((second / 'snapshot.files').read_bytes().split(b'\0')),
                         {b'a.txt', b'new', b'other', b''})

    def test_path_rereview_includes_scoped_changes_and_fixed_git_prefixes(self):
        self.repository()
        (self.repo / 'folder').mkdir()
        (self.repo / 'folder/a').write_text('before\n')
        self.git('add', '.')
        self.git('commit', '-m', 'folder')
        (self.repo / 'folder/a').write_text('after\n')
        (self.repo / 'folder/new').write_text('new scoped')
        (self.repo / 'a.txt').write_text('OUTSIDE_TRACKED_SECRET')
        self.git('config', 'diff.mnemonicPrefix', 'true')
        self.initialize('--path', 'folder', '--roles', '')
        self.call('prompts', self.iter)
        self.assertNotIn('+after', (self.iter / 'claude.prompt.md').read_text(encoding='utf-8'))
        self.call('snapshot', self.iter)
        (self.repo / 'a.txt').write_text('outside fix\n')
        (self.repo / 'outside-new').write_text('outside new fix\n')
        self.call('fixdiff', self.iter)
        second = self.run / 'iter-2'
        self.call('prompts', second)
        text = (second / 'claude.prompt.md').read_text(encoding='utf-8')
        self.assertIn('+++ b/folder/a', text)
        self.assertIn('+after', text)
        self.assertIn('new scoped', text)
        self.assertIn('-OUTSIDE_TRACKED_SECRET', text)
        self.assertIn('+outside fix', text)
        self.assertIn('outside new fix', text)
        self.assertIn('a.txt', self.read_json(second / 'target.json')['files'])
        self.call('snapshot', second)
        (self.repo / 'folder/a').write_text('third\n')
        self.call('fixdiff', second)
        third = self.run / 'iter-3'
        self.call('prompts', third)
        self.assertIn('+outside fix', (third / 'claude.prompt.md').read_text())

    def test_ja_parent_build_directory_utf8_links_and_git_line_numbers(self):
        parent = self.root / 'build'
        parent.mkdir()
        shutil.move(str(self.repo), parent / 'repo')
        self.repo = parent / 'repo'
        self.repository()
        (self.repo / 'ja.txt').write_text('本文\v続き\u2028同じ行\r\n次行\n')
        secret = self.root / 'secret'
        secret.write_text('外部の秘密本文')
        (self.repo / 'external').symlink_to(secret)
        self.ja_initialize()
        self.call('prompts', self.iter)
        text = (self.iter / 'ja-review/batch-1.txt').read_text(encoding='utf-8')
        self.assertIn('1: 本文\v続き\u2028同じ行\n2: 次行', text)
        self.assertNotIn('外部の秘密本文', text)
        self.assertNotIn('=== FILE: external', text)

    def test_ja_large_contiguous_ranges_and_pure_rename(self):
        self.repository()
        (self.repo / 'ja.txt').write_text('前\n' * 15000)
        self.git('add', '.')
        self.git('commit', '-m', 'baseline')
        (self.repo / 'ja.txt').write_text('後\n' * 15000)
        self.ja_initialize()
        jobs = self.call('prompts', self.iter)['reviewers']
        batches = [Path(j['prompt']) for j in jobs if j['source'] == 'ja-review']
        self.assertGreater(len(batches), 1)
        self.assertTrue(all(p.stat().st_size <= mr.JA_BATCH_LIMIT for p in batches))
        for batch in batches:
            with self.subTest(batch=batch.name):
                text = batch.read_text(encoding='utf-8')
                self.assertEqual(text.count('=== 指摘対象の行:'), 1)
                self.assertNotIn('1-1, 2-2', text)
        self.git('commit', '-am', 'baseline2')
        self.git('mv', 'ja.txt', 'renamed.txt')
        self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))

    def test_ja_base_scope_uses_worktree_line_numbers(self):
        self.repository()
        (self.repo / 'a.txt').write_text('一\n二\n三\n')
        self.git('commit', '-am', 'base')
        self.git('checkout', '-b', 'topic')
        (self.repo / 'a.txt').write_text('追加\n一\n二\n三\n')
        self.git('commit', '-am', 'topic')
        self.ja_initialize()
        (self.repo / 'a.txt').write_text('追加\n一\n改稿\n三\n')
        self.call('prompts', self.iter)
        text = (self.iter / 'ja-review/batch-1.txt').read_text(encoding='utf-8')
        self.assertIn('=== 指摘対象の行: 1-1, 3-3', text)

    def test_prompts_remove_stale_diff_and_surplus_ja_batches(self):
        self.repository()
        (self.repo / 'ja.txt').write_text(('語' * 100 + '\n') * 1000)
        self.ja_initialize('--diff-budget', 1)
        self.call('prompts', self.iter)
        self.assertTrue((self.iter / 'target.diff').is_file())
        self.assertTrue((self.iter / 'ja-review/batch-2.txt').is_file())
        run = self.read_json(self.run / 'run.json')
        run['diffBudget'] = mr.DIFF_BUDGET
        self.write_json(self.run / 'run.json', run)
        (self.repo / 'ja.txt').write_text('短い本文\n')
        self.call('prompts', self.iter)
        self.assertFalse((self.iter / 'target.diff').exists())
        self.assertFalse((self.iter / 'ja-review/batch-2.txt').exists())

    def test_models_effort_and_real_argv_for_both_profiles(self):
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        self.fake_agy()
        expected = {
            'default': [('claude-general', 'claude-opus-5-5', 'medium'),
                        ('codex-general', 'gpt-6.3-astra', 'medium'),
                        ('agy-general', 'gemini-4-neon-medium', None),
                        ('claude-bug-hunt', 'claude-opus-5-5', 'high')],
            'codex': [('claude-general', 'claude-opus-5-5', 'high'),
                      ('codex-general', 'gpt-6.3-astra', 'medium'),
                      ('agy-general', 'gemini-4-neon-medium', None),
                      ('codex-bug-hunt', 'gpt-6.3-astra', 'high')]}
        for profile, specs in expected.items():
            with self.subTest(profile=profile):
                self.initialize('--profile', profile, '--roles', 'bug-hunt')
                jobs = self.call('prompts', self.iter)['reviewers']
                self.assertEqual([(j['source'], j['model'], j['effort']) for j in jobs], specs)
                for cli, model_flag in [('claude', '--model'), ('codex', '-m')]:
                    parameters = {Path(j['prompt']).read_text(encoding='utf-8'): (model, effort)
                                  for j, (_, model, effort) in zip(jobs, specs) if j['cli'] == cli}
                    checks = ("import sys\nfrom pathlib import Path\nparameters=" + repr(parameters)
                              + "\nmodel,effort=parameters[sys.stdin.read()]\n"
                              + "assert sys.argv[sys.argv.index(" + repr(model_flag) + ")+1]==model\n")
                    if cli == 'claude':
                        checks += "assert sys.argv[sys.argv.index('--effort')+1]==effort\nprint('問題なし')"
                    else:
                        checks += "assert sys.argv[sys.argv.index('-c')+1]=='model_reasoning_effort=\"'+effort+'\"'\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('問題なし')"
                    self.fake(cli, checks)
                result = self.call('review', self.iter)
                self.assertTrue(all(j['status'] == 'success' for j in result['reviewers']))

    def test_skill_profile_table_matches_review_configuration(self):
        text = (CLI.parent.parent / 'SKILL.md').read_text(encoding='utf-8')
        table = text.split('| 役割 | `default`（省略時） | `codex` |\n', 1)[1]
        rows = [[cell.strip() for cell in line.strip('|').split('|')]
                for line in table.splitlines()[1:5]]
        self.assertEqual(len(rows), 4)
        self.repository()
        (self.repo / 'a.txt').write_text('change\n')
        self.fake_agy()
        for column, profile in enumerate(('default', 'codex'), 1):
            with self.subTest(profile=profile):
                self.initialize('--profile', profile, '--roles', 'bug-hunt')
                jobs = self.call('prompts', self.iter)['reviewers']
                self.assertEqual(len(jobs), 4)
                for row, job in zip(rows, jobs):
                    with self.subTest(source=job['source']):
                        documented = row[column].replace('Opus 5.5', 'claude-opus-5-5')
                        model = ' '.join(value for value in (job['model'], job['effort']) if value)
                        expected = job['cli'] + ' / ' + model if 'bug-hunt' in job['source'] else model
                        self.assertEqual(documented, expected)

    def test_gate_section_risk_probability_boundaries(self):
        self.ready_diff()
        for probability, count in [(.49, 0), (.5, 1), (0, 0), (1, 1), (-.01, None)]:
            with self.subTest(probability=probability):
                self.fake_gate(self.verdict(newRisk={'value': False}, sections=[
                    {'path': 'a.txt', 'newRiskProbability': probability}]))
                result = self.call('gate', self.iter)
                if count is None:
                    self.assertEqual(result['status'], 'not_performed')
                    self.assertEqual(result['reason'], 'invalid section risk probability')
                    self.assertEqual(result['next'], 'rereview')
                else:
                    self.assertEqual(len(result['grounds']), count)
                    self.assertEqual([g['kind'] for g in result['grounds']], ['section'] * count)

    def test_gate_empty_at_limit_and_copy_at_limit_priorities(self):
        self.repository()
        self.call('snapshot', self.iter)
        self.call('fixdiff', self.iter)
        ledger = self.read_json(self.run / 'findings.json')
        ledger['iteration'] = mr.MAX_ITERATIONS
        self.write_json(self.run / 'findings.json', ledger)
        self.assertEqual(self.call('gate', self.iter)['next'], 'finish')
        (self.repo / 'a.txt').write_text('fix\n')
        self.call('fixdiff', self.iter)
        state = self.read_json(self.iter / 'fixdiff.json')
        state['mode'] = 'copy'
        state['state'] = {'files': {}, 'diffHash': state['diffHash']}
        self.write_json(self.iter / 'fixdiff.json', state)
        (self.iter / 'snapshot.mode').write_text('copy')
        self.assertEqual(self.call('gate', self.iter)['next'], 'limit')

    def test_master_only_default_branch_fallback(self):
        self.repository()
        self.git('branch', '-m', 'master')
        base = self.git('rev-parse', 'HEAD').decode().strip()
        self.git('checkout', '-b', 'topic')
        (self.repo / 'a.txt').write_text('topic\n')
        self.git('commit', '-am', 'topic')
        self.assertEqual(self.initialize()['base'], base)

    def test_collect_rejects_changed_successful_output(self):
        self.call('prompts', self.iter, '--roles', '')
        self.call('review', self.iter)
        (self.iter / 'claude.md').write_text(self.report(1))
        self.call('collect', self.iter, code=1)
        self.assertIn('review output changed after completion', self.last_stderr)
        review = self.read_json(self.iter / 'review.json')
        review['reviewers'][0].pop('outputHash')
        self.write_json(self.iter / 'review.json', review)
        self.call('collect', self.iter, code=1)
        self.assertIn('missing review output hash', self.last_stderr)

    def test_ledger_action_failures_preserve_findings(self):
        original = (self.run / 'findings.json').read_bytes()
        source = self.root / 'bad.json'
        self.write_json(source, ['bad'])
        self.call('ledger', self.run, 'add', '--input', source, code=1)
        self.assertEqual(self.last_stderr.strip(), 'finding must be an object')
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        self.add()
        original = (self.run / 'findings.json').read_bytes()
        self.write_json(source, {'status': 'fixed'})
        self.call('ledger', self.run, 'update', 'F1', '--input', source, code=1)
        self.assertEqual(self.last_stderr.strip(), 'invalid update fields')
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        self.call('ledger', self.run, 'fix', code=1)
        self.assertEqual(self.last_stderr.strip(), 'finding IDs required')
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_fallback_render_numeric_order_single_line_and_no_fix_summary(self):
        self.add(id='F1²')
        self.add(id='F10', problem='十\n行')
        self.add(id='F2', problem='二\u2028行')
        self.call('ledger', self.run, 'fix', 'F2', '--iteration', 1, '--summary', 'FIX_SUMMARY_ONLY')
        text = (self.run / 'ledger.md').read_text(encoding='utf-8')
        self.assertIn('問題: 十 行', text)
        self.assertIn('問題: 二 行 | 修正イテレーション: 1', text)
        self.assertNotIn('FIX_SUMMARY_ONLY', text)
        self.add(id='F1')
        text = (self.run / 'ledger.md').read_text(encoding='utf-8')
        self.assertLess(text.index('ID: F1 |'), text.index('ID: F10 |'))
        self.add(id='F3')
        text = (self.run / 'ledger.md').read_text(encoding='utf-8')
        self.assertLess(text.index('ID: F3 |'), text.index('ID: F10 |'))
        self.assertIn('ID: F1² |', text)

    def test_ja_missing_template_empty_ranges_and_unsupported_cli(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n')
        skill = self.ja_skill()
        self.initialize('--ja-review', '--ja-skill', skill / 'SKILL.md', '--roles', '')
        self.assertTrue(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))
        (skill / 'references/prompt.md').unlink()
        self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))
        (skill / 'references/prompt.md').write_text('校閲して\n')
        (self.repo / 'a.txt').write_text('original\n')
        self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))
        self.fake('unsupported', "print('問題なし')")
        self.review_plan([self.job('unsupported', 'unsupported')])
        self.call('review', self.iter, code=1)
        result = self.read_json(self.iter / 'review.json')['reviewers'][0]
        self.assertEqual(result['reason'], 'unsupported CLI')
        (self.repo / 'a.txt').write_text('English change\n')
        self.initialize('--exclude', 'claude', '--exclude', 'codex', '--exclude', 'agy', '--ja-review',
                        '--ja-skill', skill, '--roles', '')
        self.call('prompts', self.iter, code=1)
        self.assertIn('no reviewer selected', self.last_stderr)
        self.assertFalse((self.iter / 'prompts.json').exists())

    def test_collect_invalid_reports_fail_with_specific_reason_and_no_artifacts(self):
        (self.repo / 'ja.txt').write_text('日本語\n')
        self.ja_initialize('--path', 'ja.txt')
        directory = self.run / 'iter-2'
        cases = [('挨拶だけ', 'claude-general', 'no valid report'),
                 (self.report(1, path='"bad\\udcff\\q"'), 'claude-general', 'invalid JSON path'),
                 (self.report(0), 'claude-general', 'invalid report line'),
                 (self.report(1) + '- 問題: 二重\n', 'claude-general', 'duplicate report field'),
                 ('問題なし\n' + self.report(1), 'claude-general', 'contradictory empty report'),
                 ('問題なし\n### 指摘1（重要度: 不明）\n- 問題: 不備', 'claude-general', 'contradictory empty report'),
                 ('指摘なし\n### medium\n- 原文: 不備', 'ja-review', 'contradictory empty report'),
                 ('### 指摘1（重要度: 高）\n- 問題: 必須欄欠落\n', 'claude-general', 'incomplete common report'),
                 ('### medium a.py:1\n- 原文: 本文\n- 理由: 理由\n', 'ja-review', 'incomplete ja report')]
        for text, source, reason in cases:
            with self.subTest(text=text):
                # 正常な報告を生成してから、対象ジョブの報告形式だけを壊す。
                self.collection_fixture(self.report(1), ja_review=source == 'ja-review')
                self.replace_review_output(directory, text, source)
                self.call('collect', directory, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertFalse((directory / 'collected.json').exists())
                self.assertFalse((directory / 'collected.md').exists())

    def test_collect_preserves_malformed_finding_and_ignores_summary_heading(self):
        text = self.report(1, problem='問題なしと判断した箇所は別\n問題なし') + '\n### 指摘2（重要度: 高）\n- 問題: 欠落\n### 指摘3（重要度: 最高）\n- 問題: 形式不正\n### 指摘一覧\n確認済み\n### 指摘まとめ\n完了'
        result = self.collection_fixture(text)
        self.assertEqual(len(result['findings']), 3)
        malformed = next(f for f in result['findings'] if f.get('parseError') == 'incomplete common report')
        self.assertIn('- 問題: 欠落', malformed['raw'])
        self.assertEqual(malformed['parseError'], 'incomplete common report')
        self.assertTrue(any(f.get('parseError') == 'malformed report heading' for f in result['findings']))
        self.assertEqual(next(f for f in result['findings'] if 'parseError' not in f)['line'], 1)

    def test_collect_invalid_previous_completion_marks_proximity_unknown(self):
        self.collection_fixture(self.report(10), '--- a/a.py\n+++ b/a.py\n@@ -10 +10 @@\n-old\n+new\n')
        (self.run / 'iter-1/fix.diff').write_text('stale')
        result = self.call('collect', self.run / 'iter-2')
        self.assertIsNone(result['findings'][0]['nearPreviousFix'])

    def test_ja_prefaced_empty_report_is_accepted(self):
        (self.repo / 'ja.txt').write_text('日本語\n')
        self.ja_initialize('--path', 'ja.txt')
        self.collection_fixture('問題なし', ja_review=True)
        self.replace_review_output(self.run / 'iter-2', '確認済み\n 指摘なし。 \n### まとめ\n完了', 'ja-review')
        self.assertEqual(self.call('collect', self.run / 'iter-2')['findings'], [])
        text = '### medium a.py:1\n- 分類: 表記\n- 原文: 不備\n- 修正案: 修正\n- 理由: 誤字\n### high\n'
        self.call('review', self.run / 'iter-2')
        self.replace_review_output(self.run / 'iter-2', text, 'ja-review')
        findings = self.call('collect', self.run / 'iter-2')['findings']
        self.assertEqual(len(findings), 2)
        self.assertTrue(any(f.get('parseError') == 'malformed report heading' for f in findings))

    def test_empty_fallback_render_has_four_empty_sections(self):
        text = (self.run / 'ledger.md').read_text(encoding='utf-8')
        self.assertTrue(text.startswith('# 台帳\n'))
        self.assertEqual(text.count('\nなし'), 4)
        self.assertEqual([line for line in text.split('\n') if line.startswith('## ')],
                         ['## 未解決', '## 修正済み', '## 保留', '## 却下'])

    def test_task_input_saves_body(self):
        body = self.root / 'task'
        body.write_text('fix')
        self.call('task', self.iter, '--input', body)
        self.assertEqual((self.iter / 'fix-task.md').read_text(encoding='utf-8'), 'fix')

    def test_invalid_import_receipt_and_missing_render_output_are_diagnosed(self):
        self.add()
        ledger = self.read_json(self.run / 'findings.json')
        ledger['findings'] = []
        self.write_json(self.run / 'findings.json', ledger)
        original = (self.run / 'findings.json').read_bytes()
        self.call('ledger', self.run, 'add', '--input', self.root / 'input.json', code=1)
        self.assertEqual(self.last_stderr.strip(), 'import receipt without finding')
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)
        self.fake('jev-guard', 'pass')
        self.call('ledger', self.run, 'render', code=1)
        self.assertEqual(self.last_stderr.strip(), 'ledger render produced no output')
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_copy_snapshot_retry_replaces_saved_link_without_writing_target(self):
        target = self.root / 'original-target'
        target.write_text('preserved')
        source = self.repo / 'link'
        source.symlink_to(target)
        self.initialize('--path', 'link')
        (self.iter / 'snapshot.files').mkdir()
        self.call('snapshot', self.iter, code=1)
        self.assertTrue((self.iter / 'snapshot/link').is_symlink())
        self.assertIn('snapshot.files', self.last_stderr)
        self.assertFalse((self.iter / 'snapshot.mode').exists())
        source.unlink()
        source.write_text('replacement')
        (self.iter / 'snapshot.files').rmdir()
        self.call('snapshot', self.iter)
        self.assertEqual(target.read_text(encoding='utf-8'), 'preserved')
        self.assertFalse((self.iter / 'snapshot/link').is_symlink())
        self.assertEqual((self.iter / 'snapshot/link').read_text(encoding='utf-8'), 'replacement')

    def test_copy_snapshot_retry_refuses_saved_directory_link_parent(self):
        outside = self.root / 'outside-directory'
        outside.mkdir()
        source = self.repo / 'folder'
        source.symlink_to(outside, target_is_directory=True)
        self.initialize('--path', 'folder')
        (self.iter / 'snapshot.files').mkdir()
        self.call('snapshot', self.iter, code=1)
        self.assertIn('snapshot.files', self.last_stderr)
        source.unlink()
        source.mkdir()
        (source / 'file').write_text('replacement')
        (self.iter / 'snapshot.files').rmdir()
        self.call('snapshot', self.iter, code=1)
        self.assertIn('file parent escapes cwd', self.last_stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_ledger_missing_input_is_diagnosed_without_changing_findings(self):
        self.add()
        original = (self.run / 'findings.json').read_bytes()
        for action, ids in [('add', []), ('update', ['F1'])]:
            with self.subTest(action=action):
                self.call('ledger', self.run, action, *ids, code=1)
                self.assertEqual(self.last_stderr.strip(), '--input required for ' + action)
                self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_git_blank_context_added_and_deleted_files_keep_proximity(self):
        self.repository()
        (self.repo / 'a.txt').write_text('before\n\nend\n')
        (self.repo / 'deleted').write_text('old\n')
        self.git('add', '.')
        self.git('commit', '-m', 'baseline')
        self.git('config', 'diff.suppressBlankEmpty', 'true')
        (self.repo / 'a.txt').write_text('after\n\nend\n')
        (self.repo / 'deleted').unlink()
        (self.repo / 'added').write_text('new\n')
        self.git('add', 'added')
        self.initialize('--roles', '')
        self.call('prompts', self.iter)
        # The public target contains the same git patch used for line selection.
        text = (self.iter / 'claude.prompt.md').read_text()
        patch = text[text.index('diff --git '):]
        result = self.collection_fixture(self.report(6, path='deleted') +
                                         self.report(7, path='deleted') +
                                         self.report(6, path='added') +
                                         self.report(7, path='added'), patch)
        self.assertEqual([f['nearPreviousFix'] for f in result['findings']], [True, False, True, False])
        self.assertIn('\n \n', patch)
        self.assertNotIn('解析不能', (self.run / 'iter-2/collected.md').read_text())

    def test_init_reviews_directory_link_itself_and_non_utf8_root(self):
        self.repository()
        outside = self.root / 'outside'
        outside.mkdir()
        (self.repo / 'link').symlink_to(outside, target_is_directory=True)
        run = self.initialize('--path', 'link', '--roles', '')
        self.assertEqual(run['paths'], ['link'])
        self.call('prompts', self.iter)
        self.assertEqual(self.read_json(self.iter / 'target.json')['files'], ['link'])
        renamed = self.root / os.fsdecode(b'repo-\xff ')
        self.repo.rename(renamed)
        self.repo = renamed
        self.assertEqual(self.initialize('--path', 'a.txt')['cwd'], str(renamed))

    def test_copy_snapshot_refuses_link_parent_even_inside_saved_root(self):
        (self.repo / 'target').mkdir()
        (self.repo / 'target/x').write_text('preserved')
        (self.repo / 'd').symlink_to('target', target_is_directory=True)
        self.initialize('--path', 'd', '--path', 'target')
        self.add(file='d/x')
        self.call('snapshot', self.iter, code=1)
        self.assertIn('snapshot parent must not be a link', self.last_stderr)
        self.assertFalse((self.iter / 'snapshot.mode').exists())
        self.assertEqual((self.repo / 'target/x').read_text(), 'preserved')

    def test_codex_missing_output_retries_and_is_absent(self):
        self.review_plan([self.job('codex', 'codex-general')])
        self.fake('codex', "print('問題なし')")
        self.call('review', self.iter, code=1)
        job = self.read_json(self.iter / 'review.json')['reviewers'][0]
        self.assertEqual(job['status'], 'absent')
        self.assertEqual(len(job['attempts']), mr.MAX_ATTEMPTS)
        self.assertTrue(all('No such file' in attempt['reason'] for attempt in job['attempts']))
        self.assertFalse(Path(job['output']).exists())

    def test_review_timeout_does_not_wait_for_detached_pipe_holder(self):
        self.review_plan([self.job('claude', 'claude-general', .05)])
        child = "import os,time\nfrom pathlib import Path\nPath('started-'+str(os.getppid())).write_text(str(os.getpid()))\ntime.sleep(60)"
        self.fake('claude', 'import subprocess,sys,time\nsubprocess.Popen([sys.executable,"-c",' +
                  repr(child) + '],start_new_session=True)\ntime.sleep(60)')
        try:
            started = time.monotonic()
            result = self.review_after_start()
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual(len(result['reviewers'][0]['attempts']), mr.MAX_ATTEMPTS)
            self.assertTrue(all(a['reason'] == 'timeout' for a in result['reviewers'][0]['attempts']))
        finally:
            for marker in self.repo.glob('started-*'):
                try:
                    os.kill(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_review_stop_timeout_preserves_other_reviewer_results(self):
        self.review_plan([self.job('claude', 'claude-general', .05), self.job('codex', 'codex-general')])
        self.fake('claude', 'import time\ntime.sleep(60)')
        launcher = """import sys,subprocess
sys.path.insert(0,sys.argv.pop(1))
import mr
def finish(process):
    process.wait(timeout=5)
    raise subprocess.TimeoutExpired('injected stop failure', 1)
mr.finish_process=finish
sys.exit(mr.main())
"""
        result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), 'review', str(self.iter)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        review = self.read_json(self.iter / 'review.json')
        self.assertEqual([job['status'] for job in review['reviewers']], ['absent', 'success'])
        self.assertIn('injected stop failure', review['reviewers'][0]['reason'])

    def test_snapshot_and_manifest_validation_do_not_publish_completion(self):
        (self.iter / 'snapshot.json').write_text('{}')
        self.call('snapshot', self.iter, code=1)
        self.assertIn('snapshot already attempted', self.last_stderr)
        self.assertFalse((self.iter / 'snapshot.mode').exists())
        (self.iter / 'snapshot.json').unlink()
        folder = self.repo / 'folder'
        folder.mkdir()
        self.add(file='folder')
        (folder / 'file').write_text('directory finding')
        self.assertEqual(self.call('snapshot', self.iter)['mode'], 'copy')
        self.assertEqual((self.iter / 'snapshot/folder/file').read_text(), 'directory finding')
        (self.iter / 'snapshot.mode').unlink()
        (self.iter / 'snapshot.json').unlink()
        shutil.rmtree(self.iter / 'snapshot')
        self.call('ledger', self.run, 'hold', 'F1', '--reason', '保留')
        (self.repo / 'a.txt').write_text('a')
        (self.iter / 'snapshot').symlink_to(self.root / 'saved')
        self.call('snapshot', self.iter, code=1)
        self.assertIn('snapshot directory must not be a link', self.last_stderr)
        self.assertFalse((self.root / 'saved').exists())
        (self.iter / 'snapshot').unlink()
        self.call('snapshot', self.iter)
        for manifest, reason in [(b'a.txt', 'invalid snapshot.files'),
                                 (b'/absolute\0', 'unsafe relative file'),
                                 (b'../outside\0', 'unsafe relative file'),
                                 (b'.\0', 'unsafe relative file')]:
            with self.subTest(manifest=manifest):
                (self.iter / 'snapshot.files').write_bytes(manifest)
                self.call('fixdiff', self.iter, code=1)
                self.assertIn(reason, self.last_stderr)
                self.assertFalse((self.iter / 'fixdiff.json').exists())
        self.call('ledger', self.root / 'missing', 'render', code=1)
        self.assertIn('review directory not found', self.last_stderr)
        self.assertFalse((self.root / 'missing').exists())
        source = self.root / 'empty-path.json'
        self.write_json(source, self.finding(file=''))
        original = (self.run / 'findings.json').read_bytes()
        self.call('ledger', self.run, 'add', '--input', source, code=1)
        self.assertIn('empty finding string', self.last_stderr)
        self.assertEqual((self.run / 'findings.json').read_bytes(), original)

    def test_ja_template_and_execution_limits_and_invalid_diff_paths(self):
        self.repository()
        (self.repo / 'a.txt').write_text('日本語\n')
        skill = self.ja_skill()
        self.initialize('--ja-review', '--ja-skill', skill, '--roles', '')
        template = skill / 'references/prompt.md'
        original = template.read_bytes()
        template.write_bytes(b'x' * mr.JA_BATCH_LIMIT)
        self.call('prompts', self.iter, code=1)
        self.assertIn('ja template exceeds batch limit', self.last_stderr)
        self.assertFalse((self.iter / 'prompts.json').exists())
        template.write_bytes(original)
        self.call('prompts', self.iter)
        plan = self.read_json(self.iter / 'prompts.json')
        job = next(j for j in plan['reviewers'] if j['source'] == 'ja-review')
        Path(job['prompt']).write_bytes(b'x' * (mr.JA_BATCH_LIMIT + 1))
        plan['reviewers'] = [job]
        self.write_json(self.iter / 'prompts.json', plan)
        self.call('review', self.iter, code=1)
        result = self.read_json(self.iter / 'review.json')
        self.assertEqual(result['reviewers'][0]['status'], 'absent')
        self.assertEqual(result['reviewers'][0]['reason'], 'ja batch exceeds limit')
        real_git = shutil.which('git')
        for patch, reason in [('--- "a/broken\n', 'invalid quoted git path'),
                              ('--- a/a.txt\n+++ b/a.txt\n@@ bad @@\n', 'invalid diff hunk'),
                              ('@@ -1 +1 @@\n', 'invalid diff hunk'),
                              ('--- "a/\\8"\n', 'unknown git path escape'),
                              ('--- "a/\\q"\n', 'unknown git path escape'),
                              ('--- "a/\\08"\n', 'invalid octal git path'),
                              ('Binary files unknown differ\n', 'cannot locate binary diff')]:
            with self.subTest(patch=patch):
                self.fake('git', 'import os,sys\nif "diff" in sys.argv:\n    print(' +
                          repr(patch) + ')\nelse:\n    os.execv(' + repr(real_git) + ', ["git", *sys.argv[1:]])')
                self.call('prompts', self.iter, code=1)
                self.assertIn('git diff: ' + reason, self.last_stderr)
                self.assertEqual(self.read_json(self.iter / 'prompts.json'), plan)
        for patch in ['diff --git a/a.txt b/a.txt\nGIT binary patch\n',
                      'diff --git a/a.txt b/a.txt\nBinary files /dev/null and b/a.txt differ\n',
                      'diff --git a/a.txt b/a.txt\nBinary files a/a.txt and /dev/null differ\n',
                      'diff --git a/old b/a.txt\nBinary files a/old and b/a.txt differ\n',
                      'diff --git "a/old\\t" "b/a.txt"\nBinary files "a/old\\t" and "b/a.txt" differ\n']:
            with self.subTest(patch=patch):
                self.fake('git', 'import os,sys\nif "diff" in sys.argv:\n    print(' +
                          repr(patch) + ')\nelse:\n    os.execv(' + repr(real_git) + ', ["git", *sys.argv[1:]])')
                self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', self.iter)['reviewers']))

    def test_invalid_fixdiff_state_is_rejected_by_all_consumers(self):
        self.ready_diff()
        valid = self.read_json(self.iter / 'fixdiff.json')
        task = self.root / 'task'
        task.write_text('fix')
        cases = [([], 'invalid fixdiff state'), ({}, 'invalid fixdiff state'),
                 (dict(valid, state=[]), 'invalid fixdiff state'),
                 (dict(valid, mode='unknown'), 'invalid fixdiff state'),
                 (dict(valid, diffHash=''), 'invalid fixdiff state'),
                 (dict(valid, mode='copy', state={'files': [], 'diffHash': 'hash'}), 'invalid fixdiff state'),
                 (dict(valid, mode='copy', state={'files': {}, 'diffHash': ''}), 'invalid fixdiff state'),
                 (dict(valid, state={'tree': ''}), 'invalid fixdiff tree')]
        for key in ('empty', 'afterCheck', 'changed'):
            cases.append((dict(valid, **{key: 1}), 'invalid fixdiff state'))
        for missing in valid:
            cases.append(({key: value for key, value in valid.items() if key != missing}, 'invalid fixdiff state'))
        for state, reason in cases:
            for command in ('fixdiff', 'task', 'gate'):
                with self.subTest(state=state, command=command):
                    self.write_json(self.iter / 'fixdiff.json', state)
                    options = ['--input', task] if command == 'task' else []
                    result = self.call(command, self.iter, *options, code=0 if command == 'gate' else 1)
                    if command == 'gate':
                        self.assertEqual(result['status'], 'not_performed')
                        self.assertEqual(result['reason'], reason)
                        self.assertEqual(result['next'], 'abort')
                    else:
                        self.assertIn(reason, self.last_stderr)

    def test_copy_rereview_keeps_saved_outside_fixes_across_iterations(self):
        self.repository()
        (self.repo / 'outside').write_text('before\n')
        (self.repo / 'empty').touch()
        self.initialize('--path', 'a.txt', '--roles', '')
        self.add(file='outside')
        self.add(file='empty')
        self.fail_tree_generation()
        self.call('snapshot', self.iter)
        (self.repo / 'outside').write_text('first fix\n')
        (self.repo / 'empty').unlink()
        self.call('fixdiff', self.iter)
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'fix')
        second = self.run / 'iter-2'
        original = (self.iter / 'fix.diff').read_bytes()
        (self.iter / 'fix.diff').write_text('tampered')
        self.call('prompts', second, code=1)
        self.assertIn('diff changed after generation', self.last_stderr)
        (self.iter / 'fix.diff').write_bytes(original)
        self.call('prompts', second)
        self.assertIn('outside', self.read_json(second / 'target.json')['files'])
        self.assertIn('empty', self.read_json(second / 'target.json')['files'])
        self.assertIn('+first fix', (second / 'claude.prompt.md').read_text())
        self.call('snapshot', second)
        self.assertIn(b'outside\0', (second / 'snapshot.files').read_bytes())
        (self.repo / 'outside').write_text('second fix\n')
        self.call('fixdiff', second)
        third = self.run / 'iter-3'
        self.call('prompts', third)
        self.assertIn('+second fix', (third / 'claude.prompt.md').read_text())
        self.assertNotIn('+first fix', (third / 'claude.prompt.md').read_text())
        self.assertIn('outside', self.read_json(third / 'target.json')['files'])

    def test_copy_rereview_non_git_and_unborn_keep_outside_fixes(self):
        skill = self.ja_skill()
        for is_git in (False, True):
            with self.subTest(git=is_git):
                if is_git:
                    self.repository(commit=False)
                    shutil.rmtree(self.iter)
                    self.fail_tree_generation()
                (self.repo / 'a.txt').write_text('範囲内\n')
                (self.repo / 'outside').write_text('変更なし\nbefore\n')
                self.initialize('--path', 'a.txt', '--roles', '', '--ja-skill', skill)
                self.add(file='outside')
                self.assertEqual(self.call('snapshot', self.iter)['mode'], 'copy')
                (self.repo / 'outside').write_text('変更なし\n範囲外修正\n')
                self.call('fixdiff', self.iter)
                second = self.run / 'iter-2'
                self.call('prompts', second, '--ja-review')
                self.assertIn('outside', self.read_json(second / 'target.json')['files'])
                self.assertIn('+範囲外修正', (second / 'claude.prompt.md').read_text())
                text = (second / 'ja-review/batch-1.txt').read_text()
                self.assertIn('=== FILE: outside\n=== 指摘対象の行: 2-2', text)
                self.assertIn('=== FILE: a.txt\n=== 指摘対象の行: 全行', text)

    def test_ja_path_rereview_selects_changed_japanese_and_skips_large_context(self):
        self.repository()
        (self.repo / 'a.txt').write_text('未変更\n' + 'x' * mr.JA_BATCH_LIMIT + '\nold\n')
        self.git('commit', '-am', 'baseline')
        skill = self.ja_skill()
        self.initialize('--path', 'a.txt', '--ja-review', '--ja-skill', skill, '--roles', '')
        (self.repo / 'a.txt').write_text('未変更\n' + 'x' * mr.JA_BATCH_LIMIT + '\nnew\n')
        second = self.run / 'iter-2'
        # 明示して起動しても、日本語に触れない変更なら ja-review のジョブを作らない。
        self.assertFalse(any(j['source'] == 'ja-review' for j in self.call('prompts', second, '--ja-review')['reviewers']))
        (self.repo / 'a.txt').write_text('未変更\n' + 'x' * mr.JA_BATCH_LIMIT + '\n変更行\n')
        self.call('prompts', second, '--ja-review')
        text = (second / 'ja-review/batch-1.txt').read_text()
        self.assertIn('=== 指摘対象の行: 3-3\n3: 変更行', text)
        self.assertNotIn('=== 指摘対象の行: 全行', text)

    def test_review_parallel_limit_runs_all_jobs(self):
        jobs = [self.job('claude', f'claude-{n}', 10) for n in range(mr.MAX_PARALLEL + 1)]
        self.review_plan(jobs)
        self.fake('claude', '''import fcntl,time
from pathlib import Path
with Path('counts').open('a+') as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    stream.seek(0)
    active, peak = map(int, (stream.read() or '0 0').split())
    stream.seek(0); stream.truncate(); stream.write(f'{active+1} {max(peak, active+1)}'); stream.flush()
time.sleep(.2)
with Path('counts').open('r+') as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    active, peak = map(int, stream.read().split())
    stream.seek(0); stream.truncate(); stream.write(f'{active-1} {peak}')
print('問題なし')
''')
        result = self.call('review', self.iter)
        self.assertEqual(len(result['reviewers']), len(jobs))
        self.assertTrue(all(j['status'] == 'success' for j in result['reviewers']))
        active, peak = map(int, (self.repo / 'counts').read_text().split())
        self.assertEqual(active, 0)
        self.assertLessEqual(peak, mr.MAX_PARALLEL)

    def test_review_job_io_failure_preserves_other_results(self):
        jobs = [self.job('claude', 'claude-general'), self.job('codex', 'codex-general')]
        self.review_plan(jobs)
        for fault in ('prompt', 'log', 'output'):
            with self.subTest(fault=fault):
                prompt = Path(jobs[0]['prompt'])
                log = mr.attempt_path(Path(jobs[0]['output']), 1, 'stdout.log')
                output = Path(jobs[0]['output'])
                if fault == 'prompt':
                    prompt.unlink()
                elif fault == 'log':
                    log.unlink(missing_ok=True)
                    log.mkdir()
                else:
                    output.unlink(missing_ok=True)
                    output.mkdir()
                try:
                    result = self.call('review', self.iter)
                    self.assertEqual([j['status'] for j in result['reviewers']], ['absent', 'success'])
                    self.assertIn('No such file' if fault == 'prompt' else 'Is a directory', result['reviewers'][0]['reason'])
                finally:
                    if fault == 'prompt':
                        prompt.write_text('review')
                    elif fault == 'log':
                        log.rmdir()
                    else:
                        output.rmdir()

    def test_guard_timeouts_leave_diagnostics_and_allow_rereview(self):
        self.ready_diff()
        task = self.root / 'task'
        task.write_text('fix')
        self.call('task', self.iter, '--input', task)
        self.call('fixdiff', self.iter)
        self.fake('jev-guard', 'import subprocess,sys,time\nfrom pathlib import Path\n'
                  'child=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"])\n'
                  'Path("guard-child").write_text(str(child.pid))\nprint("started",flush=True)\ntime.sleep(60)')
        launcher = 'import sys\nsys.path.insert(0,sys.argv.pop(1))\nimport mr\nmr.GUARD_TIMEOUT=.5\nsys.exit(mr.main())'
        for command, directory, options, code in [('gate', self.iter, [], 0),
                                                  ('rules', self.iter, [], 0),
                                                  ('ledger', self.run, ['render'], 1)]:
            with self.subTest(command=command):
                (self.repo / 'guard-child').unlink(missing_ok=True)
                (self.run / 'guard-child').unlink(missing_ok=True)
                result = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent), command,
                                         str(directory), *options], env=self.env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                if command == 'ledger':
                    self.assertIn('timed out', result.stderr)
                else:
                    output = json.loads(result.stdout)
                    self.assertEqual(output['status'], 'not_performed')
                    self.assertIn('timed out', output['reason'])
                    if command == 'gate':
                        self.assertEqual(output['next'], 'rereview')
                        self.assertIn('statsPath', output)
                        self.assertEqual(self.stats_rows()[-1]['gate']['next'], 'rereview')
                    self.assertEqual((self.iter / (command + '.stdout.log')).read_text(), 'started\n')
                marker = (self.run if command == 'ledger' else self.repo) / 'guard-child'
                pid = marker.read_text()
                self.assert_process_stopped(pid)

    def inventory_text(self, *options, timeout=None):
        result = self.call('inventory', self.iter, *options, timeout=timeout)
        return result, (self.iter / 'inventory.md').read_text(encoding='utf-8')

    def inventory_runtime(self, language):
        executable = shutil.which(language)
        self.assertIsNotNone(executable, language + ' is required for inventory tests')
        (self.bin / language).symlink_to(executable)
        if language == 'node':
            package = Path(os.environ.get('MR_TEST_TYPESCRIPT', CLI.parent.parent / 'node_modules/typescript'))
            self.assertTrue((package / 'package.json').is_file(),
                            'Set MR_TEST_TYPESCRIPT to the typescript package directory')
            modules = self.repo / 'node_modules'
            modules.mkdir(exist_ok=True)
            (modules / 'typescript').symlink_to(package.resolve(), target_is_directory=True)
            self.assertIn(int(self.read_json(package / 'package.json')['version'].split('.')[0]), (5, 6))
            package7 = os.environ.get('MR_TEST_TYPESCRIPT7')
            self.assertTrue(package7 and (Path(package7) / 'package.json').is_file(),
                            'Set MR_TEST_TYPESCRIPT7 to the TypeScript 7 package directory')
            self.assertEqual(int(self.read_json(Path(package7) / 'package.json')['version'].split('.')[0]), 7)
            return package, Path(package7)

    def test_inventory_typescript_versions_produce_same_analysis(self):
        packages = self.inventory_runtime('node')
        source = self.repo / 'versions.ts'
        content = ('const LIMIT = 30; let empty;\n'
                   'const C = class { send() { return "repeat"; } };\n'
                   'const obj = { Member: class { send() { return "repeat"; } } };\n'
                   'function run(x = 30) { return x; }\n'
                   'const 名前 = "日本語"; function 関数(x = "日本語") {}\n'
                   'namespace A { export function run() {} var scoped = 3; }\n'
                   'namespace B { export function run() {} }\n'
                   'const wrapped = (() => 42); const Wrapped = (class { run() {} });\n'
                   'const object = { wrapped: (() => 42), Wrapped: (class { run() {} }) };\n'
                   'const asserted = ((() => 42) as () => number)!;\n'
                   'const checked = (() => 42) satisfies () => number;\n'
                   'const typed = <() => number>(() => 42);\n'
                   'const named = function inner() {};\n'
                   'export default function () {}\n')
        source.write_text(content)
        self.add(file=source.name)
        baseline = None
        for package in packages:
            with self.subTest(package=str(package)):
                link = self.repo / 'node_modules/typescript'
                link.unlink()
                link.symlink_to(Path(package).resolve(), target_is_directory=True)
                result, text = self.inventory_text()
                self.assertEqual(result['unparsed'], [])
                for expected in ('LIMIT = 30', 'empty = ' + mr.NO_VALUE_MARK, 'C.send:', 'Member.send:',
                                 'run: function run(x = 30)', '"repeat" — 2回', '30 — 2回',
                                 '名前 = "日本語"', '関数: function 関数(x = "日本語")',
                                 '"日本語" — 2回', 'A.run:', 'B.run:', 'wrapped: () =>',
                                 'Wrapped.run:', 'asserted: () =>', 'checked: () =>', 'typed: () =>',
                                 'named: function inner()',
                                 'default: export default function ()'):
                    self.assertIn(expected, text)
                self.assertNotIn('\nscoped =', text)
                if baseline is None:
                    baseline = result, text
                self.assertEqual((result, text), baseline)

    def test_inventory_python_source_segments_preserve_bytes_and_multiline_values(self):
        source = 'TEXT = "日本語"; VALUE = (0x2a +\r\n    0b11)\r\nEMPTY: int\r\n'
        (self.repo / 'segments.py').write_bytes(source.encode('utf-8'))
        self.add(file='segments.py')
        result, text = self.inventory_text()
        self.assertEqual(result['unparsed'], [])
        self.assertIn('TEXT = "日本語"', text)
        self.assertIn('VALUE = 0x2a +\n    0b11 — L1', text)
        self.assertIn('EMPTY = ' + mr.NO_VALUE_MARK, text)

    def test_inventory_variable_processing_scales_with_input(self):
        elapsed = []
        for count in (2000, 20000):
            (self.repo / 'large.py').write_text(''.join(f'VALUE_{i} = {i + 3}\n' for i in range(count)))
            self.add(file='large.py', line=count)
            started = time.monotonic()
            result, text = self.inventory_text()
            elapsed.append(time.monotonic() - started)
            self.assertEqual(result['parsedFiles'], 1)
            self.assertEqual(result['unparsed'], [])
            self.assertTrue(result['truncated'])
            self.assertIn(f'VALUE_{count - 1} = {count + 2}', text)
        # 入力10倍に対し、項目ごとの全文走査による二乗の増加を検出する。
        self.assertLess(elapsed[1] / elapsed[0], 30)

    def test_inventory_empty_and_status_filter(self):
        result, text = self.inventory_text()
        self.assertEqual(result['targetFiles'], 0)
        self.assertEqual(result['parsedFiles'], 0)
        self.assertFalse(result['truncated'])
        self.assertIn('対象0ファイル', text)
        self.assertEqual(self.read_json(self.iter / 'inventory.json'), result)
        self.call('inventory', self.run, code=1)
        self.assertIn('iteration must be', self.last_stderr)
        for status in ('fixed', 'on_hold', 'rejected'):
            self.add(file=status + '.py', problem='不備（他: ' + status + '_other.py:1）')
        self.call('ledger', self.run, 'fix', 'F1', '--iteration', 1, '--summary', 'done')
        self.call('ledger', self.run, 'hold', 'F2', '--reason', 'later')
        self.call('ledger', self.run, 'reject', 'F3', '--reason', 'invalid')
        self.add(file='unresolved.py', problem='不備（他: unresolved_other.py:1）')
        result, _ = self.inventory_text()
        self.assertEqual(result['targetFiles'], 2)
        self.assertEqual({entry['file'] for entry in result['unparsed']}, {'unresolved.py', 'unresolved_other.py'})

    def test_inventory_python_ast_and_literal_identity(self):
        source = '''"""doc text"""
LIMIT = 30
ALIAS: int = LIMIT
LEFT, RIGHT = (3, 4)
if True:
    CONDITIONAL = "request failed"
class Client(Base, flag="x"):
    field = 20
    @route("path")
    async def send(self, x: int = 30, /, *, y="request failed") -> str:
        """doc text"""
        def nested():
            return "request failed", 'request\\x20failed', -42, 42, -42
        return nested()
@route("path")
def f():
    return ("x", 0, 0, 1, 1, -1, -1, "", "", " ", " ", True, True, False, False, None, None, 30.0, 30.0)
'''
        (self.repo / 'a.py').write_text(source)
        self.add(file='a.py', line=9, problem='不備（他: a.py:12, "a,b.py":-）')
        (self.repo / 'a,b.py').write_text('')
        self.add(file='a.py')
        result, text = self.inventory_text()
        self.assertEqual((result['targetFiles'], result['parsedFiles']), (2, 2))
        self.assertEqual(result['methods'], {'Python': 'ast'})
        for expected in ('LIMIT = 30', 'ALIAS = LIMIT', 'LEFT = (3, 4)', 'RIGHT = (3, 4)',
                         'CONDITIONAL =', 'Client.send', 'Client.send.nested', 'async def send',
                         '"request failed" — 4回', '-42 — 2回', '30.0 — 2回', f'L{source.splitlines().index("def f():") + 2}×2',
                         '"path" — 2回', '"x" — 2回', "Client: class Client(Base, flag='x')"):
            self.assertIn(expected, text)
        self.assertNotIn('field =', text)
        self.assertNotIn('doc text', text)
        self.assertNotIn('True —', text)
        self.assertNotIn('42 — 3回', text)
        for value in ('1', '-1', '0', 'True', 'False', 'None', '""', '" "', '"\\t"'):
            self.assertNotIn('\n' + value + ' —', text)
        (self.repo / 'a,b.py').write_text('Z = 3\nA = 4\n')
        self.add(file='./a.py', line=9)
        result, text = self.inventory_text()
        self.assertEqual(result['targetFiles'], 2)
        self.assertLess(text.index('Z ='), text.index('A ='))
        (self.repo / 'a.py').write_text('X: int\na["repeat"] = 3\nb["repeat"] = 4\nlookup[tuple(part for part in values)] = 3\n(A, [B, *REST]) = values\n')
        result, text = self.inventory_text()
        self.assertIn('X = ' + mr.NO_VALUE_MARK + ' — L1', text)
        self.assertNotIn('\npart =', text)
        for name in ('A', 'B', 'REST'):
            self.assertIn('\n' + name + ' = values', text)
        self.assertIn('\n"repeat" — 2回', text)

    def test_inventory_paths_and_partial_parse_failure(self):
        (self.repo / 'good.py').write_text('X = 3\n')
        (self.repo / 'bad.py').write_text('def broken(:\n')
        (self.repo / 'note.md').write_text('not source')
        (self.repo / 'folder.py').mkdir()
        (self.repo / 'linked.py').symlink_to(self.repo / 'good.py')
        outside = self.root / 'outside'
        outside.mkdir()
        (self.repo / 'escape').symlink_to(outside, target_is_directory=True)
        self.add(file='good.py', problem='不備（他: bad.py:1, missing.py:1, note.md:1, '
                 'linked.py:1, folder.py:1, ../unsafe.py:1, escape/x.py:1, malformed）')
        self.add(file='good.py', problem='不備（他: ../unsafe.py:1, malformed）')
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 1)
        self.assertEqual(result['targetFiles'], 5)
        self.assertEqual(len(result['unparsed']), 7)
        self.assertEqual(result['unsupported'][0]['file'], 'note.md')
        self.assertEqual(result['unsupported'][0]['reason'], 'unsupported language')
        self.assertIn('X = 3', text)
        self.assertIn('解析不能7件（対象外の不正位置を含む）', text)
        self.assertNotIn('## note.md', text)
        for entry in result['unparsed'] + result['unsupported']:
            self.assertIn(entry['file'] + ' — ' + entry['reason'], text)
        self.assertLess(text.index('note.md —'), text.index('## good.py'))
        _, limited = self.inventory_text('--max-bytes', 200)
        self.assertLessEqual(len(limited.encode()), 200)
        reasons = {entry['file']: entry['reason'] for entry in result['unparsed']}
        for name, reason in {'bad.py': 'invalid syntax', 'missing.py': 'not a regular file',
                             'linked.py': 'symbolic link', 'folder.py': 'not a regular file',
                             '../unsafe.py': 'unsafe relative file', 'escape/x.py': 'file parent escapes cwd',
                             'malformed': 'invalid location'}.items():
            self.assertIn(reason, reasons[name])

    def test_inventory_python_encodings_annotations_and_templates(self):
        source = ('# coding: latin-1\r\nNAME = "caf\xe9"\r\n'
                  'def f(x: "annotation", y: "annotation"):\r\n'
                  '    return f"plain", "plain", f"fragment{30}", f"fragment{30}", "caf\xe9", f"{x:{31}}", f"{x:{31}}", f"{x:>10}", f"{x:>10}", f"{x:.2f}", f"{x:.2f}"')
        (self.repo / 'encoded.py').write_bytes(source.encode('latin-1'))
        self.add(file='encoded.py')
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 1)
        self.assertIn('café', text)
        self.assertIn('30 — 2回', text)
        self.assertNotIn('"annotation" —', text)
        self.assertNotIn('"fragment" —', text)
        self.assertIn('31 — 2回', text)
        self.assertNotIn('">10" —', text)
        self.assertNotIn('".2f" —', text)
        self.assertIn('\n"plain" — 2回', text)
        if hasattr(mr.ast, 'TypeAlias'):
            (self.repo / 'encoded.py').write_text('type Choice = Literal["type-only", "type-only"]\nclass Box[T]: pass\n')
            result, text = self.inventory_text()
            self.assertEqual(result['unparsed'], [])
            self.assertIn('Choice: type Choice = Literal["type-only", "type-only"] — L1', text)
            self.assertNotIn('\n"type-only" —', text)
            self.assertIn('Box: class Box[T]', text)

    def test_inventory_typescript_real_compiler_and_project_resolution(self):
        packages = self.inventory_runtime('node')
        (self.repo / 'a.tsx').write_text('''export const LIMIT = 30;
export let first = "request failed", second = 'request failed';
export const run = async (x: number = 30): Promise<number> => x;
export class Client { send(x: string): string { return "request failed"; } }
export interface Options { value: "type-only"; other: "type-only"; }
export type Result = string | number;
export enum State { Ready = 3, Done = 4 }
function outer() { var innerVar = 3; function inner() { return -(42); } return -(0x2a); }
foo(function () { return "cb"; }, () => "cb");
try {} catch (caught) {}
export default class { m() { return "x"; } }
foo(class { anonymous() {} });
const node = <div>jsx text</div>;
const tpl = `plain`; const tpl2 = 'plain';
const C = (class { constructor() {} get value() { return 3; } set value(x: number) {} handler = () => 42; });
const obj = { send: () => 42, Member: class { send() {} } };
class Derived extends mixin("runtime") {}
const instance = mixin("runtime")<string>;
for (let loop = 0; loop < 2; loop++) {}
{ const block = 3; let local = 4; var moduleVar = 5; }
import thing from "module-only"; export {thing} from "module-only";
import alias = require("module-only");
const X = class Y { m() {} };
type Imported = import("module-only").Thing;
class Decorated {
  @Get("decorator") ["computed"](@Arg("decorator") {a = "binding"} = {}) {
    return ["computed", "binding"];
  }
}
''')
        self.add(file='a.tsx')
        for compiler_package in packages:
            with self.subTest(package=str(compiler_package)):
                link = self.repo / 'node_modules/typescript'
                link.unlink()
                link.symlink_to(compiler_package.resolve(), target_is_directory=True)
                result, text = self.inventory_text()
                self.assertEqual(result['unparsed'], [])
                self.assertEqual(result['methods'], {'TypeScript': 'TypeScript compiler API'})
                for expected in ('LIMIT = 30', 'run: async (x: number = 30): Promise<number> =>', 'Client.send', 'Options', 'Result', 'State',
                                 'outer.inner', '"request failed" — 3回', '-42 — 2回', '"plain" — 2回'):
                    self.assertIn(expected, text)
                self.assertNotIn('"type-only" —', text)
                for expected in ('Y.m: m()', 'C: class', 'C.constructor: constructor()', 'C.value: get value()',
                                 'C.value: set value(x: number)', 'C.handler: () =>', 'send: () =>',
                                 'Member.send: send()', 'moduleVar = 5', '"runtime" — 2回',
                                 '"decorator" — 2回', '"computed" — 2回', '"binding" — 2回',
                                 '"cb" — 2回', 'default.m:', '\nanonymous: anonymous()'):
                    self.assertIn(expected, text)
                for excluded in ('\ninnerVar =', '\ncaught =', '\nnull:', '\nundefined:', '\n: ', '\nloop =', '\nblock =', '\nlocal =', '"module-only" —'):
                    self.assertNotIn(excluded, text)
        package = self.repo / 'packages/app'
        package.mkdir(parents=True)
        shutil.move(str(self.repo / 'node_modules'), package / 'node_modules')
        shutil.move(str(self.repo / 'a.tsx'), package / 'nested.tsx')
        self.call('ledger', self.run, 'update', 'F1', '--input', self.inventory_update(file='packages/app/nested.tsx'))
        self.assertEqual(self.inventory_text()[0]['parsedFiles'], 1)
        # cwd の外のパッケージにフォールバックしない。
        shutil.move(str(package / 'node_modules'), self.root / 'node_modules')
        result, _ = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 0)
        self.assertEqual(result['unparsed'][0]['file'], 'packages/app/nested.tsx')
        self.assertIn('typescript not found within project root', result['unparsed'][0]['reason'])
        # 空のパッケージがあっても、Node がルート外のものにフォールバックしない。
        empty = self.repo / 'node_modules/typescript'
        empty.mkdir(parents=True)
        (empty / 'package.json').write_text('{}')
        result, _ = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 0)
        self.assertEqual(result['unparsed'][0]['file'], 'packages/app/nested.tsx')
        self.assertIn('outside selected typescript package', result['unparsed'][0]['reason'])
        shutil.rmtree(self.root / 'node_modules')
        (empty / 'package.json').write_text('{"main":"index.cjs"}')
        (empty / 'index.cjs').write_text('module.exports = {};')
        result, _ = self.inventory_text()
        self.assertEqual(result['unparsed'][0]['file'], 'packages/app/nested.tsx')
        self.assertIn("Cannot find module 'typescript/unstable/ast'", result['unparsed'][0]['reason'])
        (empty / 'index.cjs').write_text('throw "parser failed";')
        result, _ = self.inventory_text()
        self.assertIn('parser failed', result['unparsed'][0]['reason'])

    def inventory_update(self, **fields):
        path = self.root / 'update.json'
        self.write_json(path, fields)
        return path

    def test_inventory_javascript_extensions_and_syntax_errors(self):
        packages = self.inventory_runtime('node')
        for package in packages:
            with self.subTest(package=package):
                link = self.repo / 'node_modules/typescript'
                link.unlink()
                link.symlink_to(Path(package).resolve(), target_is_directory=True)
                for extension in ('js', 'jsx', 'mjs', 'cjs', 'ts', 'tsx', 'TS'):
                    name = 'source.' + extension
                    (self.repo / name).write_text('const f = (x = "message") => "message";' +
                                                  ('<div />;' if extension in ('jsx', 'tsx') else ''))
                    if package == packages[0]:
                        self.add(file=name)
                (self.repo / 'broken.ts').write_text('const value = ;')
                if package == packages[0]:
                    self.add(file='broken.ts')
                result, text = self.inventory_text()
                self.assertEqual(result['parsedFiles'], 7)
                self.assertEqual(len(result['unparsed']), 1)
                self.assertEqual(text.count('"message" — 2回'), 7)
                self.assertEqual(result['unparsed'][0]['file'], 'broken.ts')
                self.assertIn('Expression expected', result['unparsed'][0]['reason'])
                (self.repo / 'source.js').write_text('var values = [08, 8, 09, 9, 052, 42]; const {x = "repeat"} = () => "repeat";')
                result, text = self.inventory_text()
                self.assertEqual(result['parsedFiles'], 7)
                self.assertIn('"repeat" — 2回', text)
                for value in ('08', '09', '052'):
                    self.assertIn('\n' + value + ' — 2回', text)

    def test_inventory_go_real_parser_and_no_module_resolution(self):
        self.inventory_runtime('go')
        goenv = self.root / 'goenv'
        goenv.write_text('GOFLAGS=-mod=vendor\n')
        self.env.update(GOENV=str(goenv), GOTOOLCHAIN='go99.0', GOFLAGS='-mod=vendor',
                        GOPROXY='https://invalid', GOSUMDB='invalid', GOWORK='/missing/go.work',
                        GO111MODULE='on')
        (self.repo / 'a.go').write_text('''package demo
import "missing.invalid/package"
const ( Limit = 30; Next = iota; Another )
var first, second = "request failed", `request failed`
type Client[T any] struct { value T }
func (c *Client[T]) Send(x int) string { return "request failed" }
func Retry[T any](x T) T { _ = -(42); _ = -(0x2a); _ = +(42); _ = 42; return x }
func (Client[T]) Value() {}
func (c Client[T]) Named() {}
var a, b = pair()
var callback = func() { _ = "inside"; _ = "inside" }
//line generated.go:900
func f(x int) int
func crossing() {
//line generated.go:1
    _ = 33; _ = 33
}
''')
        (self.repo / 'broken.go').write_text('package demo\nfunc (')
        self.add(file='a.go', problem='不備（他: broken.go:2）')
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 1)
        self.assertEqual(result['methods'], {'Go': 'go/parser + go/ast'})
        self.assertEqual(len(result['unparsed']), 1)
        self.assertEqual(result['unparsed'][0]['file'], 'broken.go')
        self.assertIn('expected', result['unparsed'][0]['reason'])
        self.assertNotIn('対象外の不正位置', text)
        for expected in ('Limit = 30', 'Next = iota', 'Client.Send', 'Retry',
                         'Another = ［直前の定数式を省略継承］ — L3',
                         'Client.Value: func (Client[T]) Value()', 'Client.Named: func (c Client[T]) Named()',
                         'a = pair() — L10', 'b = pair() — L10', '"inside" — 2回',
                         '"request failed" — 3回', '-42 — 2回', '\n42 — 2回', 'f: func f(x int) int — L13',
                         'crossing: func crossing() — L14', '33 — 2回: L16×2'):
            self.assertIn(expected, text)

    def test_inventory_missing_and_invalid_external_parsers(self):
        for name in ('a.ts', 'a.go'):
            (self.repo / name).write_text('anything')
            self.add(file=name)
        result, _ = self.inventory_text()
        self.assertEqual(result['unparsed'], [{'file': 'a.go', 'reason': 'go not installed'},
                                              {'file': 'a.ts', 'reason': 'node not installed'}])
        counter = self.root / 'build-count'
        count_build = 'from pathlib import Path\nPath(' + repr(str(counter)) + ').open("a").write("build\\n")\n'
        (self.repo / 'second.go').write_text('package demo')
        self.add(file='second.go')
        empty = {'variables': [], 'declarations': [], 'literals': []}
        for body, reason in (('print(' + repr(json.dumps(empty)) + ')', None),
                             ("print('not json')", 'Expecting value'),
                             ("print('{}')", 'invalid inventory response'),
                             ("raise SystemExit('parser failed')", 'parser failed')):
            with self.subTest(body=body):
                self.fake('node', body)
                counter.unlink(missing_ok=True)
                self.fake('go', count_build + 'import sys\nfrom pathlib import Path\n'
                          'output = Path(sys.argv[sys.argv.index("-o") + 1])\n'
                          'output.write_text(' + repr('#!' + sys.executable + '\n' + body) + ')\n'
                          'output.chmod(0o755)')
                result, _ = self.inventory_text()
                self.assertEqual(counter.read_text().splitlines(), ['build'])
                self.assertEqual(result['parsedFiles'], 3 if reason is None else 0)
                self.assertEqual([entry['file'] for entry in result['unparsed']],
                                 [] if reason is None else ['a.go', 'a.ts', 'second.go'])
                for entry in result['unparsed']:
                    self.assertIn(reason, entry['reason'])
        launcher = 'import sys\nsys.path.insert(0,sys.argv.pop(1))\nimport mr\nmr.INVENTORY_TIMEOUT=.1\nsys.exit(mr.main())'
        for body, reason in (('raise SystemExit("build failed")', 'build failed'),
                             ('pass', 'go build produced no executable'),
                             ('import time\ntime.sleep(30)', 'timed out')):
            with self.subTest(reason=reason):
                counter.unlink(missing_ok=True)
                self.fake('go', count_build + body)
                output = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent),
                                         'inventory', str(self.iter)], env=self.env,
                                        capture_output=True, text=True)
                self.assertEqual(output.returncode, 0, output.stderr)
                result = json.loads(output.stdout)
                self.assertEqual(self.read_json(self.iter / 'inventory.json'), result)
                failures = [entry for entry in result['unparsed'] if entry['file'].endswith('.go')]
                self.assertEqual(counter.read_text().splitlines(), ['build'])
                self.assertEqual(len(failures), 2)
                self.assertEqual(failures[0]['reason'], failures[1]['reason'])
                self.assertIn(reason, failures[0]['reason'])

    def test_inventory_timeout_and_stale_output(self):
        (self.repo / 'a.ts').write_text('const a = 3;')
        self.add(file='a.ts')
        self.fake('node', 'import time\ntime.sleep(30)')
        (self.iter / 'inventory.md').write_text('STALE')
        launcher = 'import sys\nsys.path.insert(0,sys.argv.pop(1))\nimport mr\nmr.INVENTORY_TIMEOUT=.1\nsys.exit(mr.main())'
        output = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent),
                                 'inventory', str(self.iter)], env=self.env, capture_output=True, text=True)
        self.assertEqual(output.returncode, 0, output.stderr)
        result = json.loads(output.stdout)
        text = (self.iter / 'inventory.md').read_text()
        self.assertIn('timed out', result['unparsed'][0]['reason'])
        self.assertEqual(result['unparsed'][0]['file'], 'a.ts')
        self.assertEqual(self.read_json(self.iter / 'inventory.json'), result)
        self.assertNotIn('STALE', text)
        (self.run / 'findings.json').write_text('{}')
        self.call('inventory', self.iter, code=1)
        self.assertFalse((self.iter / 'inventory.md').exists())
        self.assertFalse((self.iter / 'inventory.json').exists())

    def test_inventory_limits_and_priorities(self):
        source = 'FAR = "' + '長' * 200 + '"\n'
        source += 'def far(' + ', '.join('argument' + str(i) for i in range(30)) + '):\n    return "' + 'rare' * 30 + '", "' + 'rare' * 30 + '"\n'
        source += '\n' * 30 + 'def near():\n    return "common", "common", "common"\n'
        (self.repo / 'a.py').write_text(source)
        self.add(file='a.py', line=35)
        result, text = self.inventory_text('--max-bytes', 500)
        self.assertLessEqual(len(text.encode('utf-8')), 500)
        self.assertTrue(result['truncated'])
        self.assertIn('省略: 項目', text)
        self.assertNotIn('長い表示も省略', text)
        self.assertIn('near', text)
        self.assertIn('common', text)
        self.assertNotIn('rare', text)
        self.assertNotIn('\nfar:', text)
        self.assertNotIn('\nFAR =', text)
        for budget in (1, 6, 7, 40, 200, 1000):
            with self.subTest(budget=budget):
                result, text = self.inventory_text('--max-bytes', budget)
                self.assertLessEqual(len(text.encode('utf-8')), budget)
                if budget in (1, 6, 7, 40):
                    self.assertEqual(text, '~' if budget < 7 else '省略\n')
                elif budget == 200:
                    self.assertTrue(text.startswith('# 修正前の既存一覧\n'))
                    self.assertIn('省略: 項目5件、ファイル1件。', text)
                    self.assertNotIn('## a.py', text)
        (self.repo / 'a.py').write_text('def near(' + 'argument' * 20 + '): pass\n' +
                                      '\n' * 10 + 'def far(): pass\n' +
                                      'VALUES = (' + repr('long' * 30) + ',) * 0\n' +
                                      'VALUES = (' + ', '.join([repr('long' * 30)] * 3 + ['"small"'] * 2) + ')\n')
        self.call('ledger', self.run, 'update', 'F1', '--input', self.inventory_update(line=1))
        for budget in (400, 500, 600, 700):
            with self.subTest(budget=budget):
                _, text = self.inventory_text('--max-bytes', budget)
                if '\nfar:' in text:
                    self.assertIn('\nnear:', text)
                if '\n"small" —' in text:
                    self.assertIn('\n"' + 'long' * 29, text)
        for value in (0, -1):
            self.call('inventory', self.iter, '--max-bytes', value, code=1)
            self.assertIn('limits must be positive', self.last_stderr)
        self.call('inventory', self.iter, '--max-bytes', 'nan', code=2)

    def test_inventory_atomic_output_and_no_extra_invalidation(self):
        (self.repo / 'a.py').write_text('X = 3')
        self.add(file='a.py')
        self.inventory_text()
        saved = (self.iter / 'inventory.md').read_bytes()
        self.call('prompts', self.iter, '--roles', '')
        self.assertEqual((self.iter / 'inventory.md').read_bytes(), saved)
        self.add(file='a.py')
        self.assertEqual((self.iter / 'inventory.md').read_bytes(), saved)
        for filename in (mr.INVENTORY_FILE, mr.INVENTORY_JSON_FILE):
            with self.subTest(filename=filename):
                self.inventory_text()
                self.fail_replacement(self.iter / filename, 'inventory', self.iter)
                self.assertFalse((self.iter / mr.INVENTORY_FILE).exists())
                self.assertFalse((self.iter / mr.INVENTORY_JSON_FILE).exists())
        target = self.root / 'untouched'
        target.write_text('untouched')
        (self.iter / 'inventory.md').symlink_to(target)
        self.inventory_text()
        self.assertEqual(target.read_text(), 'untouched')

    def test_inventory_exact_numeric_values_and_exclusions(self):
        (self.repo / 'numbers.py').write_text('''VALUES = (+42, 0x2a, 42.0, 4.2e1, - 42, -0x2a,
    0, 0.0, -0, 1, 1.0, -1, -1.0, True, True, False, False, None, None, "", "", " ", " ", "\\t", "\\t",
    9007199254740992, 9007199254740993, 1e400, 1e400, 23j, 23j, b"bytes-only", b"bytes-only")
''')
        self.add(file='numbers.py')
        result, text = self.inventory_text()
        self.assertEqual(result['unparsed'], [])
        for value in ('42 — 2回', '42.0 — 2回', '-42 — 2回', '1e400 — 2回'):
            self.assertIn('\n' + value, text)
        self.assertNotIn('9007199254740992 — 2回', text)
        self.assertNotIn('1.0 —', text)
        self.assertNotIn('\n0 —', text)
        for value in ('23j', 'b"bytes-only"', '-1', 'True', 'False', 'None', '""', '" "', '"\\t"'):
            self.assertNotIn('\n' + value + ' —', text)

        empty = {'variables': [], 'declarations': [], 'literals': []}
        for suffix in ('ts', 'go'):
            name = 'extreme.' + suffix
            (self.repo / name).write_text('')
            self.add(file=name)
        exponent_error = 'numeric exponent exceeds inventory limit'
        for raw, kind, reason in (('9' * 4300, 'number', None),
                                  ('9' * 4301, 'number', None),
                                  ('9' * 4301 + 'n', 'bigint', None),
                                  ('9' * 4301 + '.0', 'number', None),
                                  ('0.' + '9' * 4301, 'number', None),
                                  (f'1e{mr.INVENTORY_MAX_EXPONENT}', 'number', None),
                                  (f'1e-{mr.INVENTORY_MAX_EXPONENT}', 'number', None),
                                  (f'0x1p{mr.INVENTORY_MAX_EXPONENT}', 'number', None),
                                  (f'0x1p-{mr.INVENTORY_MAX_EXPONENT}', 'number', None),
                                  (f'1e{mr.INVENTORY_MAX_EXPONENT + 1}', 'number', exponent_error),
                                  (f'1e-{mr.INVENTORY_MAX_EXPONENT + 1}', 'number', exponent_error),
                                  (f'0x1p{mr.INVENTORY_MAX_EXPONENT + 1}', 'number', exponent_error),
                                  ('1e99999999', 'number', exponent_error),
                                  ('0x1p999999999', 'number', exponent_error),
                                  ('0x1p-999999999', 'number', exponent_error)):
            with self.subTest(kind=kind, length=len(raw), reason=reason):
                response = {**empty, 'literals': [{'kind': kind, 'value': raw, 'line': 1}] * 2}
                body = 'print(' + repr(json.dumps(response)) + ')'
                self.fake('node', body)
                self.fake('go', 'import sys\nfrom pathlib import Path\n'
                          'output = Path(sys.argv[sys.argv.index("-o") + 1])\n'
                          'output.write_text(' + repr('#!' + sys.executable + '\n' + body) + ')\n'
                          'output.chmod(0o755)')
                result, text = self.inventory_text(timeout=mr.INVENTORY_TIMEOUT)
                if reason is None:
                    self.assertEqual(result['unparsed'], [])
                    self.assertEqual(result['parsedFiles'], 3)
                    shown = raw if len(raw) <= mr.INVENTORY_VALUE_CHARS else raw[:mr.INVENTORY_VALUE_CHARS - 1] + '…'
                    self.assertEqual(text.count(shown + ' — 2回'), 2)
                else:
                    self.assertEqual([entry['file'] for entry in result['unparsed']],
                                     ['extreme.go', 'extreme.ts'])
                    for entry in result['unparsed']:
                        self.assertIn(reason, entry['reason'])

    def test_inventory_bad_bytes_and_special_files_do_not_block(self):
        fixtures = {'bad.py': b'\xff', 'bad.ts': b'\xff', 'bad.go': b'\xff', 'null.py': b'X = "\0"',
                    'bom.py': b'\xef\xbb\xbfX = 3\r\n', 'empty.py': b'', 'note': b'plain'}
        for name, content in fixtures.items():
            (self.repo / name).write_bytes(content)
            self.add(file=name)
        os.mkfifo(self.repo / 'pipe.py')
        self.add(file='pipe.py')
        (self.repo / 'denied.py').write_text('X = 3')
        self.add(file='denied.py')
        launcher = """import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import mr
original = Path.read_bytes
def read_bytes(path):
    if path.name == 'denied.py':
        raise PermissionError('Permission denied')
    return original(path)
with patch.object(Path, 'read_bytes', read_bytes):
    sys.exit(mr.main())
"""
        output = subprocess.run([sys.executable, '-c', launcher, str(CLI.parent),
                                 'inventory', str(self.iter)], env=self.env, capture_output=True, text=True)
        self.assertEqual(output.returncode, 0, output.stderr)
        result = json.loads(output.stdout)
        text = (self.iter / mr.INVENTORY_FILE).read_text()
        self.assertEqual(result['parsedFiles'], 2)
        self.assertEqual(len(result['unparsed']), 6)
        self.assertEqual(len(result['unsupported']), 1)
        self.assertIn('bom.py', text)
        reasons = {entry['file']: entry['reason'] for entry in result['unparsed']}
        for name, reason in {'bad.py': 'encoding', 'null.py': 'null bytes',
                             'pipe.py': 'not a regular file'}.items():
            self.assertIn(reason, reasons[name])
        self.assertIn('Permission denied', reasons['denied.py'])
        for name in ('bad.ts', 'bad.go'):
            self.assertIn('utf-8', reasons[name])
        (self.repo / 'bad.py').write_bytes(b'# coding: bogus\nX = 3')
        (self.repo / 'null.py').write_text('X = ' + '+'.join(['2'] * 10000))
        result, _ = self.inventory_text()
        reasons = {entry['file']: entry['reason'] for entry in result['unparsed']}
        self.assertIn('unknown encoding', reasons['bad.py'])
        (self.repo / 'bad.py').write_bytes(b'# coding: rot_13\nX = 3')
        result, _ = self.inventory_text()
        reasons = {entry['file']: entry['reason'] for entry in result['unparsed']}
        self.assertIn('not a text encoding', reasons['bad.py'])
        self.assertIn('recursion', reasons['null.py'].lower())

    def test_inventory_truncation_order_lines_and_exact_byte_boundary(self):
        (self.repo / 'priority.py').write_text(
            'def far(' + ', '.join('argument' + str(i) + ': str' for i in range(20)) + '):\n    pass\n' + '\n' * 100 + 'def near():\n    pass\n' +
            '\n'.join('VALUE = "repeated"' for _ in range(30)))
        self.add(file='priority.py', line=104)
        result, text = self.inventory_text()
        self.assertTrue(result['truncated'])
        self.assertIn('出現行を6行省略', text)
        self.assertLess(text.index('near:'), text.index('far:'))
        self.assertEqual(self.inventory_text()[1], text)
        signature = next(row for row in text.splitlines() if row.startswith('far: ')).split(' — L')[0][len('far: '):]
        self.assertEqual(len(signature), mr.INVENTORY_SIGNATURE_CHARS)
        self.assertTrue(signature.endswith('…'))
        result, limited = self.inventory_text('--max-bytes', 650)
        self.assertIn('near:', limited)
        self.assertNotIn('far:', limited)
        self.assertLessEqual(len(limited.encode()), 650)
        (self.repo / 'priority.py').write_text('VALUE = "ellipsis…"')
        result, text = self.inventory_text()
        self.assertFalse(result['truncated'])
        size = len(text.encode())
        self.assertEqual(self.inventory_text('--max-bytes', size)[1], text)
        result, shorter = self.inventory_text('--max-bytes', size - 1)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(shorter.encode()), size - 1)
        name = 'N' * (mr.INVENTORY_SIGNATURE_CHARS + 1)
        (self.repo / 'priority.py').write_text(name + ' = "' + 'v' * 121 + '"\n' +
                                             'def f():\n    return "' + 'd' * 121 + '", "' + 'd' * 121 + '"\n')
        result, text = self.inventory_text()
        self.assertTrue(result['truncated'])
        self.assertIn('\n' + name[:239] + '… = "' + 'v' * 118 + '… — L1', text)
        self.assertIn('\n"' + 'd' * 118 + '… — 2回', text)
        self.assertIn('省略: 項目0件、ファイル0件（長い表示も省略）。', text)
        (self.repo / 'priority.py').write_text('VALUE = "' + 'v' * 121 + '"')
        result, text = self.inventory_text()
        self.assertTrue(result['truncated'])
        self.assertIn('省略: 項目0件、ファイル0件（長い表示も省略）。', text)
        signature = 'def ' + 'f' * (mr.INVENTORY_SIGNATURE_CHARS - 6) + '():'
        self.assertEqual(len(signature), mr.INVENTORY_SIGNATURE_CHARS + 1)
        (self.repo / 'priority.py').write_text(signature + '\n    pass\n')
        result, text = self.inventory_text()
        self.assertTrue(result['truncated'])
        self.assertIn(': ' + signature[:-2] + '… — L1', text)
        (self.repo / 'priority.py').write_text('FAR = "' + '長' * 200 + '"\ndef far0():\n    pass\n\ndef near(' +
                                             'argument' * 8 + ': str):\n    pass\n')
        self.call('ledger', self.run, 'update', 'F1', '--input', self.inventory_update(line=5))
        result, text = self.inventory_text('--max-bytes', 560)
        self.assertTrue(result['truncated'])
        self.assertLess(text.index('near:'), text.index('far0:'))
        (self.repo / 'priority.py').write_text('Z = A = 3\ndef z(): pass\ndef a(): pass\n')
        self.call('ledger', self.run, 'update', 'F1', '--input', self.inventory_update(line=None))
        (self.repo / 'a.py').write_text('Z = A = 3')
        self.add(file='a.py', line=None)
        result, text = self.inventory_text()
        self.assertLess(text.index('## a.py'), text.index('## priority.py'))
        for block in self.inventory_blocks(text):
            if 'A = 3' in block:
                self.assertLess(block.index('A ='), block.index('Z ='))
        self.assertLess(text.index('z: def z()'), text.index('a: def a()'))
        (self.repo / 'a.ts').write_text('')
        self.add(file='a.ts')
        surrogate = '\udcff' * 50
        empty = {'variables': [], 'declarations': [], 'literals': []}
        for kind, entries in (
                ('variables', [{'name': surrogate, 'value': '3', 'line': 1, 'endLine': 1}]),
                ('variables', [{'name': 'VALUE', 'value': surrogate, 'line': 1, 'endLine': 1}]),
                ('declarations', [{'name': surrogate, 'signature': 'class C', 'line': 1, 'endLine': 1}]),
                ('declarations', [{'name': 'C', 'signature': surrogate, 'line': 1, 'endLine': 1}]),
                ('literals', [{'kind': 'string', 'value': surrogate, 'line': 1}] * 2)):
            with self.subTest(kind=kind, entries=entries):
                response = {**empty, kind: entries}
                self.fake('node', 'print(' + repr(json.dumps(response)) + ')')
                result, text = self.inventory_text()
                self.assertTrue(result['truncated'])
                self.assertIn('省略: 項目0件、ファイル0件（長い表示も省略）。', text)
                self.assertIn('…', text)

    def test_inventory_unparsed_shapes_and_run_state(self):
        (self.repo / 'a.ts').write_text('const a = 3;')
        self.add(file='a.ts')
        empty = {'variables': [], 'declarations': [], 'literals': []}
        responses = [({**empty, 'declarations': [{'name': '', 'signature': 'def f()', 'line': 1, 'endLine': 1}]}, 'invalid inventory declaration'),
                     ({**empty, 'literals': [{'kind': 'string', 'value': 3, 'line': 1}]}, 'invalid inventory literal'),
                     ({**empty, 'variables': [{'name': 'a', 'line': 1, 'endLine': 1}]}, 'invalid inventory declaration'),
                     ([], 'invalid inventory response'),
                     ({**empty, 'extra': []}, 'invalid inventory response'),
                     ({'variables': [], 'literals': []}, 'invalid inventory response'),
                     ({**empty, 'literals': [None]}, 'invalid inventory line'),
                     ({**empty, 'literals': [{'kind': 'unknown', 'value': '3', 'line': 1}]}, 'invalid inventory literal'),
                     ({**empty, 'literals': [{'kind': 'number', 'value': '3', 'line': 0}]}, 'invalid inventory line'),
                     ({**empty, 'literals': [{'kind': 'number', 'value': 'not a number', 'line': 1}]}, 'invalid numeric literal'),
                     ({**empty, 'literals': [{'kind': 'number', 'value': '.', 'line': 1}]}, 'invalid numeric literal: .'),
                     ({**empty, 'literals': [{'kind': 'number', 'value': '42n', 'line': 1}]}, 'invalid bigint literal'),
                     ({**empty, 'literals': [{'kind': 'number', 'value': '1n', 'line': 1}]}, 'invalid bigint literal'),
                     ({**empty, 'literals': [{'kind': 'bigint', 'value': '1', 'line': 1}]}, 'invalid bigint literal'),
                     ({**empty, 'declarations': [{'name': 'f', 'line': 1, 'endLine': 1}]}, 'invalid inventory declaration'),
                     ({**empty, 'variables': [{'name': 'a', 'value': '3', 'line': 1, 'endLine': 0}]}, 'invalid inventory declaration')]
        for response, reason in responses:
            with self.subTest(response=response):
                self.fake('node', 'print(' + repr(json.dumps(response)) + ')')
                result, _ = self.inventory_text()
                self.assertEqual(result['unparsed'], [{'file': 'a.ts', 'reason': reason +
                    (': not a number' if reason == 'invalid numeric literal' else '')}])
        (self.run / 'run.json').write_text('{}')
        self.call('inventory', self.iter, code=1)
        self.assertFalse((self.iter / 'inventory.md').exists())
        self.assertFalse((self.iter / 'inventory.json').exists())

    def test_inventory_typescript_literals_and_nearest_package(self):
        packages = self.inventory_runtime('node')
        package = self.repo / 'nested/app'
        package.mkdir(parents=True)
        (package / 'sample.ts').write_text('''const [left, right] = [2, 3];
const {value: renamed} = {value: 2};
let unset: number;
function use(x: "type-only", y: "type-only") {
  const regex = [/regexOnly/g, /regexOnly/g];
  return [`head${30}`, `head${30}`, 42n, 0x2an, +(42), 0x2a,
    -(42n), -(0x2an), "escaped\\x20value", 'escaped value',
    0, 0, -1, -1, 1, 1, true, true, false, false, null, null, undefined, undefined, "", "", " ", " ", "\t", "\t"];
}
''')
        self.add(file='nested/app/sample.ts')
        for compiler_package in packages:
            with self.subTest(package=str(compiler_package)):
                link = self.repo / 'node_modules/typescript'
                link.unlink()
                link.symlink_to(compiler_package.resolve(), target_is_directory=True)
                result, text = self.inventory_text()
                self.assertEqual(result['unparsed'], [])
                for value in ('left =', 'right =', 'renamed =', 'unset = ' + mr.NO_VALUE_MARK, '\n42n — 2回',
                              '\n-42n — 2回', '\n42 — 2回', '"escaped value" — 2回', '30 — 2回'):
                    self.assertIn(value, text)
                self.assertNotIn('regexOnly', text.split('### 重複リテラル')[1])
                self.assertNotIn('"head" —', text)
                self.assertNotIn('"type-only" —', text)
                for value in ('0', '-1', '1', 'true', 'false', 'null', 'undefined', '""', '" "', '"\\t"'):
                    self.assertNotIn('\n' + value + ' —', text)
        # 近いパッケージが壊れていても、親のパッケージで暗黙に代替しない。
        modules = package / 'node_modules/typescript'
        modules.mkdir(parents=True)
        (modules / 'package.json').write_text('{"main":"missing.js"}')
        result, _ = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 0)
        self.assertEqual(result['unparsed'][0]['file'], 'nested/app/sample.ts')
        self.assertIn('Cannot find module', result['unparsed'][0]['reason'])

    def test_inventory_go_type_literals_and_nested_types(self):
        self.inventory_runtime('go')
        (self.repo / 'types.go').write_text('''package demo
var first [30]int
var second [30]int
func work(a [30]int) { type Local struct { Name string }; _ = Local{} }
var left = 0x1.8p+2
var right = 6.0
var octal = 052
var decimal = 42
var binary = []string{"\\xff", "\\xff", "\\xfe", "\\xfd"}
var values = []any{'界', '界', 23i, 23i, +(42), 0, 0, -1, -1, 1, 1, true, true, false, false, nil, nil, "", "", " ", " ", "\t", "\t"}
''')
        self.add(file='types.go')
        result, text = self.inventory_text()
        self.assertEqual(result['unparsed'], [])
        self.assertNotIn('\n23i —', text)
        self.assertNotIn("\n'界' —", text)
        self.assertNotIn('30 —', text)
        self.assertIn('work.Local', text)
        self.assertIn('0x1.8p+2 — 2回', text)
        self.assertIn('\n052 — 3回', text)
        self.assertNotIn(' — 4回', text)
        self.assertIn('\n"\\xff" — 2回', text)
        self.assertIn('first = ' + mr.NO_VALUE_MARK + ' — L2', text)
        for value in ('0', '-1', '1', 'true', 'false', 'nil', '""', '" "', '"\\t"'):
            self.assertNotIn('\n' + value + ' —', text)

    def test_inventory_source_is_not_executed_and_source_notation_is_preserved(self):
        name = 'quote[1]#`.py'
        source = 'raise RuntimeError("must not execute")\n'
        source += 'MESSAGE = "<script>*unsafe*</script>"\n'
        source += 'OTHER = "<script>*unsafe*</script>"\n'
        (self.repo / name).write_text(source)
        self.add(file=name)
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 1)
        self.assertIn('<script>*unsafe*</script>', text)
        self.assertIn(name, text)
        self.assertNotIn(r'quote\[1\]\#\`', text)
        non_utf8 = os.fsdecode(b'non-utf8-\xff.py')
        (self.repo / non_utf8).write_text('VALUE = 3')
        self.add(file=non_utf8)
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 2)
        self.assertIn('## ' + json.dumps(non_utf8) + ' — Python', text)
        filenames = ('a  b.PY', 'tab\tname.py', 'line\nname.py', '日本 語.py',
                     'ctrl\x01name.py', 'del\x7fname.py')
        for filename in filenames:
            (self.repo / filename).write_text('VALUE = 3')
            self.add(file=filename)
        result, text = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 2 + len(filenames))
        for filename in filenames:
            self.assertIn('## ' + json.dumps(filename, ensure_ascii=False) + ' — Python', text)
        long_name = 'n' * mr.INVENTORY_SIGNATURE_CHARS + '.py'
        (self.repo / long_name).write_text('')
        self.add(file=long_name)
        result, text = self.inventory_text()
        self.assertIn('## ' + long_name[:mr.INVENTORY_SIGNATURE_CHARS - 1] + '… — Python', text)
        self.assertIn('長い表示も省略', text)
        self.inventory_runtime('node')
        self.inventory_runtime('go')
        marker = self.root / 'executed'
        (self.repo / 'source.TS').write_text('require("node:fs").writeFileSync(' + json.dumps(str(marker)) + ', "bad");')
        (self.repo / 'source.go').write_text('package main\nimport "os"\nfunc init() { os.WriteFile(' +
                                            json.dumps(str(marker)) + ', []byte("bad"), 0600) }\nfunc main() {}')
        self.add(file='source.TS')
        self.add(file='source.go')
        result, _ = self.inventory_text()
        self.assertEqual(result['parsedFiles'], 5 + len(filenames))
        self.assertEqual(result['unparsed'], [])
        self.assertFalse(marker.exists())

    def test_inventory_many_files_keep_high_frequency_literals(self):
        for index in range(12):
            name = 'file' + str(index).zfill(2) + '.py'
            (self.repo / name).write_text('')
            self.add(file=name)
        (self.repo / 'file00.py').write_text('VALUE = 3')
        (self.repo / 'file01.py').write_text('def work(): pass')
        (self.repo / 'file11.py').write_text('VALUE = ["frequent", "frequent", "frequent"]')
        result, text = self.inventory_text('--max-bytes', 700)
        self.assertTrue(result['truncated'])
        self.assertIn('file11.py', text)
        self.assertIn('"frequent" — 3回', text)
        self.assertLessEqual(len(text.encode()), 700)
        shown = len(re.findall(r'^## ', text, re.M))
        self.assertEqual(shown, 3)
        self.assertIn('ファイル9件。', text)

    def inventory_blocks(self, text):
        blocks, fence, content = [], None, []
        for line in text.splitlines():
            if fence is None:
                if re.fullmatch(r'`{3,}', line):
                    fence = line
                    content = []
            elif re.fullmatch(r' {0,3}`{' + str(len(fence)) + r',}[ \t]*', line):
                blocks.append('\n'.join(content))
                fence = None
            else:
                content.append(line)
        self.assertIsNone(fence, 'inventory code block was not closed')
        return blocks

    def test_inventory_source_symbols_and_backticks_are_not_escaped(self):
        source = '''EXPECTED_ERRORS = ["a  b", "```", "````````", "# heading"]
TEXT = """line one
````````
### source heading
line two"""
def read_lines(x: list[str]) -> str | None:
    return "```", "````````", "# heading"
'''
        (self.repo / 'symbols.py').write_text(source)
        self.add(file='symbols.py')
        result, text = self.inventory_text()
        self.assertFalse(result['truncated'])
        blocks = self.inventory_blocks(text)
        for expected in ('EXPECTED_ERRORS = ["a  b", "```", "````````", "# heading"]',
                         'read_lines: def read_lines(x: list[str]) -> str | None:',
                         '### source heading', '"```" — 2回'):
            self.assertTrue(any(expected in block for block in blocks), expected)
        for escaped in (r'EXPECTED\_ERRORS', r'list\[str\]', r'\|', r'\>', r'\`'):
            self.assertNotIn(escaped, text)
        size = len(text.encode())
        self.assertEqual(self.inventory_text('--max-bytes', size)[1], text)
        result, shorter = self.inventory_text('--max-bytes', size - 1)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(shorter.encode()), size - 1)
        self.inventory_blocks(shorter)

    def test_inventory_typescript_signature_keeps_source_symbols(self):
        packages = self.inventory_runtime('node')
        (self.repo / 'symbols.ts').write_text('''export const EXPECTED_ERRORS = ["value"];
export type DiffLine = { text: string };
export const read_lines = (rows: DiffLine[]): string | undefined => undefined;
''')
        self.add(file='symbols.ts')
        for compiler_package in packages:
            with self.subTest(package=str(compiler_package)):
                link = self.repo / 'node_modules/typescript'
                link.unlink()
                link.symlink_to(compiler_package.resolve(), target_is_directory=True)
                result, text = self.inventory_text()
                self.assertEqual(result['unparsed'], [])
                blocks = self.inventory_blocks(text)
                signature = 'read_lines: (rows: DiffLine[]): string | undefined =>'
                self.assertTrue(any(signature in block for block in blocks), text)
                self.assertIn('EXPECTED_ERRORS', text)
                for escaped in (r'EXPECTED\_ERRORS', r'DiffLine\[\]', r'\|', r'\>'):
                    self.assertNotIn(escaped, text)

    def test_inventory_empty_and_omitted_categories_are_distinct(self):
        (self.repo / 'categories.py').write_text('def read_lines():\n    pass\n')
        self.add(file='categories.py')
        result, complete = self.inventory_text()
        self.assertFalse(result['truncated'])
        self.assertIn('### モジュール変数\nなし\n', complete)
        self.assertIn('### 重複リテラル\nなし\n', complete)
        self.assertNotIn('なし／省略', complete)
        (self.repo / 'categories.py').write_text(
            'LONG_VALUE = "' + '長' * 200 + '"\n' +
            'def read_lines():\n    return "duplicate", "duplicate"\n')
        result, limited = self.inventory_text('--max-bytes', 700)
        self.assertTrue(result['truncated'])
        self.assertIn('### モジュール変数\n上限により1件省略。\n', limited)
        self.assertIn('read_lines:', limited)
        self.assertIn('"duplicate" — 2回', limited)
        self.assertNotIn('なし／省略', limited)
        self.assertLessEqual(len(limited.encode()), 700)
        self.inventory_blocks(limited)

    def test_inventory_partial_category_reports_omitted_count(self):
        (self.repo / 'functions.py').write_text('def near():\n    pass\n' + '\n' * 10 +
            '\n'.join('def far' + str(index) + '(' + ', '.join('argument' + str(i) for i in range(20)) +
                      '):\n    pass' for index in range(3)))
        self.add(file='functions.py', line=1)
        result, text = self.inventory_text('--max-bytes', 500)
        self.assertTrue(result['truncated'])
        self.assertIn('near:', text)
        self.assertIn('上限により3件省略。', text)
        self.assertIn('### モジュール変数\nなし\n', text)
        self.assertIn('### 重複リテラル\nなし\n', text)
        self.assertLessEqual(len(text.encode()), 500)
        self.inventory_blocks(text)
