#!/usr/bin/env python3
"""검토 결함 재현(12-17, memdb-kit) — 고쳐졌는지 본다.

R1 [K3] 운영본 일감 번호를 첫 자리만 바꾼 숫자 · 실제 진단 업무 제목 · 질문 예가 남았나(낱말은 해시로만 둔다)
R2 settings.json · CLAUDE.md 가 symlink 일 때 install · uninstall 이 링크를 일반 파일로 바꾸나
R3 --path 없는 CLI 의 기본 path 가 claude-sessions 없는 새 환경에서 훅(연 폴더 그대로)과 같은가

실행: MEMDB_TEST_ADMIN_DSN="host=<소켓 폴더> dbname=postgres" python3 tests/test_review_repro_kit_1217.py -v
R1 · R2 는 DB 가 필요 없다(R2 는 install --no-db). R3 의 끝-끝 시험은 임시 DB claude_mem_kittest_r3_* 를 만들고 지운다.
"""

import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
KIT = os.path.dirname(HERE)
PY = sys.executable


def _h(w):
    return hashlib.sha256(w.encode('utf-8')).hexdigest()[:20]


# R1 — 운영본에서 첫 자리만 바꾼 번호 4개 · 원래 번호 4개 · 진단 업무 낱말(영문 약칭 · 항목 번호 · 한글 두 낱말)
R1_DIGITS = {'b4093bfce94dde1eb41d', '9819017de361f03164fd', '37681a2a5b6bb0e0725f', 'a270c8a21b366d2330b7',
             'c106002191dcf7d75182', '0a2275f3bc3c5a53f9fb', 'c69c21ce30afa92d6df9', 'ab3a010b25da7bdffe30'}
R1_TOKENS = {'b19ac188ab74836f41f8'}                              # 소문자로 본 영문 낱말
R1_COMPOUND = {'df57ad4314ecf27d1bb5', 'd710b3e42cdce5fc9631'}    # 하이픈으로 이은 항목 번호(소문자)
R1_HANGUL = {'d640d2980d78a33fe574', 'bbe93d3da5f709143126'}
SKIP = {'.git', '__pycache__'}


def kit_files():
    for root, dirs, names in os.walk(KIT):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for n in names:
            fp = os.path.join(root, n)
            if not os.path.islink(fp) and not n.endswith('.pyc'):
                yield fp


class R1Leak(unittest.TestCase):
    def test_no_derived_issue_numbers_or_titles(self):
        hits = []
        for fp in kit_files():
            try:
                with open(fp, encoding='utf-8') as f:
                    lines = f.read().splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for n, ln in enumerate(lines, 1):
                rel = f'{os.path.relpath(fp, KIT)}:{n}'
                for d in re.findall(r'\d+', ln):
                    if _h(d) in R1_DIGITS:
                        hits.append(f'{rel}: 번호')
                for t in re.findall(r'[A-Za-z]+', ln):
                    if _h(t.lower()) in R1_TOKENS:
                        hits.append(f'{rel}: 약칭')
                for t in re.findall(r'[A-Za-z]+-\d+', ln):
                    if _h(t.lower()) in R1_COMPOUND:
                        hits.append(f'{rel}: 항목 번호')
                for run in re.findall(r'[가-힣]+', ln):
                    for i in range(len(run)):
                        for j in range(i + 2, min(len(run), i + 4) + 1):
                            if _h(run[i:j]) in R1_HANGUL:
                                hits.append(f'{rel}: 한글 낱말')
        self.assertEqual(hits, [], '\n'.join(hits[:40]))


# ---------------------------------------------------------------- R2 symlink

SETTINGS_BEFORE = b'''{
    "hooks": {
        "SessionStart": [{"hooks": [{"type": "command", "command": "echo other-start"}]}]
    },
    "theme": "dark"
}
'''
CLAUDE_BEFORE = b'# my rules\n\n- keep it short\n'


class R2Symlink(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='memdbkit-r2-'))
        self.home = os.path.join(self.tmp, 'home')
        self.dot = os.path.join(self.home, 'dotfiles', 'claude')
        self.cl = os.path.join(self.home, '.claude')
        self.mh = os.path.join(self.tmp, 'memdb-home')
        os.makedirs(self.dot)
        os.makedirs(self.cl)
        os.makedirs(os.path.join(self.home, 'Workspace'))
        self.st_real = os.path.join(self.dot, 'settings.json')
        self.md_real = os.path.join(self.dot, 'CLAUDE.md')
        with open(self.st_real, 'wb') as f:
            f.write(SETTINGS_BEFORE)
        with open(self.md_real, 'wb') as f:
            f.write(CLAUDE_BEFORE)
        self.st = os.path.join(self.cl, 'settings.json')
        self.md = os.path.join(self.cl, 'CLAUDE.md')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self):
        e = {k: v for k, v in os.environ.items() if not k.startswith(('MEMDB_', 'CLAUDE_'))}
        e['HOME'] = self.home
        return e

    def run_inst(self, *args):
        p = subprocess.run([PY, os.path.join(KIT, 'lib', 'memdb_install.py'), *args], capture_output=True,
                           text=True, env=self.env(), timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def install(self):
        return self.run_inst('install', '--no-db', '--home', self.mh, '--settings', self.st, '--write-claude-md',
                             '--claude-md', self.md, '--python', PY, '--workspace', os.path.join(self.home, 'Workspace'))

    def uninstall(self):
        return self.run_inst('uninstall', '--home', self.mh, '--settings', self.st)

    def read(self, fp):
        with open(fp, 'rb') as f:
            return f.read()

    def roundtrip(self, st_target, md_target):
        os.symlink(st_target, self.st)
        os.symlink(md_target, self.md)
        link_st, link_md = os.readlink(self.st), os.readlink(self.md)
        self.install()
        self.assertTrue(os.path.islink(self.st), 'install 뒤 settings.json 이 링크가 아님')
        self.assertTrue(os.path.islink(self.md), 'install 뒤 CLAUDE.md 가 링크가 아님')
        self.assertEqual((os.readlink(self.st), os.readlink(self.md)), (link_st, link_md))
        data = json.loads(self.read(self.st_real))
        self.assertEqual(len(data['hooks']), 6, '훅은 링크가 가리키는 원본에 들어가야 함')
        self.assertEqual(data['hooks']['SessionStart'][0]['hooks'][0]['command'], 'echo other-start')
        self.assertIn(b'<!-- memdb-kit:begin -->', self.read(self.md_real))
        self.assertTrue(self.read(self.md_real).startswith(CLAUDE_BEFORE))
        self.uninstall()
        self.assertTrue(os.path.islink(self.st), 'uninstall 뒤 settings.json 이 링크가 아님')
        self.assertEqual(os.readlink(self.st), link_st)
        self.assertEqual(self.read(self.st_real), SETTINGS_BEFORE, 'uninstall 뒤 원본이 설치 전과 다름')
        # 링크 폴더 쪽에 남는 것: 백업만(일반 파일), .tmp 는 없음
        left = sorted(os.listdir(self.cl)) + sorted(os.listdir(self.dot))
        self.assertFalse([x for x in left if x.endswith('.tmp')], left)

    def test_absolute_links(self):
        self.roundtrip(self.st_real, self.md_real)

    def test_relative_links(self):
        self.roundtrip(os.path.join('..', 'dotfiles', 'claude', 'settings.json'),
                       os.path.join('..', 'dotfiles', 'claude', 'CLAUDE.md'))

    def test_link_chain(self):
        mid = os.path.join(self.home, 'mid')
        os.makedirs(mid)
        os.symlink(self.st_real, os.path.join(mid, 'settings.json'))
        os.symlink(self.md_real, os.path.join(mid, 'CLAUDE.md'))
        self.roundtrip(os.path.join(mid, 'settings.json'), os.path.join(mid, 'CLAUDE.md'))
        self.assertTrue(os.path.islink(os.path.join(mid, 'settings.json')))

    def test_random_repeat(self):
        """install · uninstall 을 무작위 횟수 · 순서로 되풀이해도 링크 유지 · 끝 상태 = 설치 전."""
        os.symlink(self.st_real, self.st)
        seed = random.randrange(1 << 30)
        rnd = random.Random(seed)
        seq = [rnd.choice(('i', 'u')) for _ in range(6)] + ['u']
        for op in seq:
            (self.install if op == 'i' else self.uninstall)()
            self.assertTrue(os.path.islink(self.st), f'seed={seed} seq={seq}')
        self.assertEqual(self.read(self.st_real), SETTINGS_BEFORE, f'seed={seed} seq={seq}')
        print(f'  seed={seed} seq={"".join(seq)}', file=sys.stderr)


# ---------------------------------------------------------------- R3 기본 path

class R3DefaultPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix='memdbkit-r3-'))
        cls.ws = os.path.join(cls.tmp, 'Workspace')
        cls.proj = os.path.join(cls.ws, 'proj')
        cls.sub = os.path.join(cls.proj, 'src')
        os.makedirs(cls.sub)
        cls.roots = os.path.join(cls.tmp, 'memdb_roots')
        with open(cls.roots, 'w') as f:
            f.write(f'{cls.ws}/**\n')
        cls.db = None

    @classmethod
    def tearDownClass(cls):
        if cls.db:
            import kit_testlib as kt
            kt.drop_db(cls.db)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def env(cls, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith(('MEMDB_', 'CLAUDE_'))}
        e.update(HOME=cls.tmp, MEMDB_WORKSPACE=cls.ws, MEMDB_ROOTS_FILE=cls.roots,
                 MEMDB_LOG_DIR=os.path.join(cls.tmp, 'log'), MEMDB_BACKUP_DIR=os.path.join(cls.tmp, 'backup'),
                 MEMDB_CONF=os.path.join(cls.tmp, 'none.conf'))
        e.update(extra)
        return e

    def cli_path(self, cwd):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import memdb_core as mc; '
                'print(mc.resolve_path(None)); print(mc.dir_to_ltree(sys.argv[2]))')
        p = subprocess.run([PY, '-c', code, os.path.join(KIT, 'lib'), self.proj], capture_output=True, text=True,
                           cwd=cwd, env=self.env(MEMDB_DSN='dbname=none'))
        self.assertEqual(p.returncode, 0, p.stderr)
        cli, hook = p.stdout.split()
        return cli, hook

    def test_1_unit_no_claude_sessions(self):
        cli, hook = self.cli_path(self.proj)
        self.assertEqual(cli, 'ws.proj')
        self.assertEqual(cli, hook, '--path 없는 CLI path 와 훅(연 폴더) path 가 다름')

    def ensure_db(self):
        if 'MEMDB_TEST_ADMIN_DSN' not in os.environ:
            self.skipTest('MEMDB_TEST_ADMIN_DSN 없음')
        import kit_testlib as kt
        if not type(self).db:
            type(self).db = kt.new_db_name('r3_')
            type(self).dsn = kt.create_db(type(self).db)
        return type(self).dsn

    def memdb(self, cwd, *args):
        p = subprocess.run([PY, os.path.join(KIT, 'bin', 'memdb'), *args], capture_output=True, text=True, cwd=cwd,
                           env=self.env(MEMDB_DSN=self.dsn), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def session_start(self):
        sid = 'kittest-r3-' + uuid.uuid4().hex[:8]
        tp = os.path.join(self.tmp, sid + '.jsonl')
        open(tp, 'w').close()
        inp = {'session_id': sid, 'cwd': self.proj, 'transcript_path': tp, 'source': 'startup',
               'hook_event_name': 'SessionStart'}
        p = subprocess.run([PY, os.path.join(KIT, 'hooks', 'memdb_hook.py')], input=json.dumps(inp), text=True,
                           capture_output=True, cwd=self.proj, timeout=30,
                           env=self.env(MEMDB_DSN=self.dsn, CLAUDE_PROJECT_DIR=self.proj))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.strip(), 'SessionStart 출력 없음: ' + p.stderr)
        return json.loads(p.stdout)['hookSpecificOutput']['additionalContext']

    def path_of(self, title):
        import psycopg2
        with psycopg2.connect(self.dsn) as c, c.cursor() as cur:
            cur.execute('select path::text from mem.items where title = %s', (title,))
            return [r[0] for r in cur.fetchall()]

    def test_2_e2e_fact_todo_reach_session_state(self):
        """규칙 조각대로 --path 없이 남긴 fact · todo 가 ws.proj 에 들어가고, 연 폴더 세션 상태에 나오나.
        (fact 는 「주의」 절 설계상 제목에 금지 낱말이 있고 표시되는 할 일과 낱말 3개 이상 겹쳐야 나온다.)"""
        self.ensure_db()
        tag = uuid.uuid4().hex[:6]
        todo = f'R3 프로덕션 테이블 정리 작업 문서 {tag}'
        fact = f'R3 프로덕션 테이블 정리 작업 지우면 안 됨 {tag}'
        self.memdb(self.proj, 'add', '--kind', 'todo', '--title', todo)
        self.memdb(self.proj, 'add', '--kind', 'fact', '--title', fact)
        self.assertEqual(self.path_of(todo), ['ws.proj'])
        self.assertEqual(self.path_of(fact), ['ws.proj'])
        ctx = self.session_start()
        self.assertTrue(ctx.startswith('[memdb 상태 — ws.proj'), ctx[:80])
        self.assertIn(todo, ctx)
        self.assertIn(fact, ctx, ctx)

    def test_3_info_subfolder_cwd(self):
        """참고(결함 본문 밖): 세션 안에서 cd 로 하위 폴더에 간 뒤 --path 없이 남긴 할 일 · 주의 fact 가
        연 폴더(ws.proj) 상태에 오나."""
        self.ensure_db()
        cli, _hook = self.cli_path(self.sub)
        tag = uuid.uuid4().hex[:6]
        todo = f'R3 하위 캐시 서버 설정 정리 {tag}'
        fact = f'R3 하위 캐시 서버 설정 지우면 안 됨 {tag}'
        self.memdb(self.sub, 'add', '--kind', 'todo', '--title', todo)
        self.memdb(self.sub, 'add', '--kind', 'fact', '--title', fact)
        ctx = self.session_start()
        print(f'\n  하위 폴더 cwd → CLI path {cli} · DB path {self.path_of(todo)} · 연 폴더 상태에 '
              f'할 일 보임={todo in ctx} · 주의 fact 보임={fact in ctx}', file=sys.stderr)

    def test_4_info_top_claude_sessions_only(self):
        """참고(결함 본문 밖): 워크스페이스 최상위에만 claude-sessions 가 있을 때(옛 저장본 관례) CLI 와 훅 path."""
        top = os.path.join(self.ws, 'claude-sessions')
        os.makedirs(top)
        try:
            cli, hook = self.cli_path(self.proj)
        finally:
            os.rmdir(top)
        print(f'\n  최상위에만 claude-sessions → CLI {cli} · 훅 {hook}', file=sys.stderr)


if __name__ == '__main__':
    unittest.main()
