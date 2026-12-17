#!/usr/bin/env python3
"""설치 시험 — install.sh → 훅 6개 모의 실행 → uninstall.sh 를 임시 HOME · 임시 DB 로.

실행: MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres" python3 tests/test_install.py -v
실제 ~/.claude · 실제 DB 는 건드리지 않는다: HOME 을 임시 폴더로 바꾸고, DB 는 claude_mem_kittest_inst_* 를
install 이 만들게 한 뒤 끝에 지운다. MEMDB_HOME 도 임시 폴더(--home — 코드를 그리로 복사)다.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kit_testlib as kt  # noqa: E402

KIT = kt.KIT
PY = sys.executable

# 설치 전 settings.json — 다른 훅 · 다른 키가 있고, 표준 꼴(들여쓰기 2)이 아닌 손으로 쓴 꼴
BEFORE = b'''{
    "env": {"EDITOR": "vim"},
    "hooks": {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": "echo other-start", "timeout": 3}]}
        ],
        "Stop": [
            {"matcher": "", "hooks": [{"type": "command", "command": "echo other-stop"}]}
        ]
    },
    "theme": "dark"
}
'''


def clean_env(home, **extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith(('MEMDB_', 'CLAUDE_'))}
    e['HOME'] = home
    if 'MEMDB_TEST_ADMIN_DSN' in os.environ:
        e['MEMDB_TEST_ADMIN_DSN'] = os.environ['MEMDB_TEST_ADMIN_DSN']
    e.update(extra)
    return e


class InstallRoundTrip(unittest.TestCase):
    """K2: install → 훅 6개 등록 · 모의 SessionStart 가 [memdb 상태 · uninstall 뒤 settings.json 이 설치 전과 같음."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix='memdbkit-inst-'))
        cls.home = os.path.join(cls.tmp, 'home')
        cls.mh = os.path.join(cls.tmp, 'memdb-home')
        cls.ws = os.path.join(cls.home, 'Workspace')
        cls.proj = os.path.join(cls.ws, 'proj')
        os.makedirs(os.path.join(cls.home, '.claude'))
        os.makedirs(cls.proj)
        cls.settings = os.path.join(cls.home, '.claude', 'settings.json')
        with open(cls.settings, 'wb') as f:
            f.write(BEFORE)
        cls.db = kt.new_db_name('inst_')
        cls.dsn = kt.dsn_for(cls.db)
        cls.env = clean_env(cls.home)

    @classmethod
    def tearDownClass(cls):
        kt.drop_db(cls.db)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sh(self, script, *args, env=None):
        p = subprocess.run(['bash', os.path.join(KIT, script), *args], capture_output=True, text=True,
                           env=env or self.env, timeout=300)
        return p.returncode, p.stdout, p.stderr

    def install(self, *extra):
        return self.sh('install.sh', '--home', self.mh, '--dsn', self.dsn, '--workspace', self.ws,
                       '--python', PY, *extra)

    def settings_json(self):
        with open(self.settings, encoding='utf-8') as f:
            return json.load(f)

    def ours(self, data):
        """이벤트 → 이 memdb 훅 항목 목록."""
        out = {}
        for ev, groups in (data.get('hooks') or {}).items():
            for g in groups:
                for h in g.get('hooks') or []:
                    if os.path.join(self.mh, 'hooks', 'memdb_hook.py') in h.get('command', ''):
                        out.setdefault(ev, []).append(h)
        return out

    def test_1_dry_run_changes_nothing(self):
        rc, out, err = self.install('--dry-run')
        self.assertEqual(rc, 0, out + err)
        self.assertIn('(시험 — 아무것도 바꾸지 않음)', out)
        self.assertIn('됨  PostgreSQL ≥ 14', out)
        self.assertIn('됨  확장 ltree', out)
        self.assertIn('됨  확장 pg_trgm', out)
        with open(self.settings, 'rb') as f:
            self.assertEqual(f.read(), BEFORE)
        self.assertFalse(os.path.exists(self.mh))
        self.assertFalse(kt.db_exists(self.db))
        self.assertEqual([x for x in os.listdir(os.path.dirname(self.settings)) if 'memdb-bak' in x], [])

    def test_2_install(self):
        rc, out, err = self.install()
        self.assertEqual(rc, 0, out + err)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines() if not x.startswith(('  복사', '- ', '**'))),
              file=sys.stderr)
        self.assertTrue(kt.db_exists(self.db))
        data = self.settings_json()
        ours = self.ours(data)
        self.assertEqual(sorted(ours), sorted(['SessionStart', 'UserPromptSubmit', 'Stop', 'PreCompact', 'PostCompact',
                                               'SessionEnd']))
        for ev, hs in ours.items():
            self.assertEqual(len(hs), 1, ev)
            self.assertEqual(hs[0]['timeout'], 5)
            self.assertEqual(hs[0].get('async', False), ev == 'Stop', ev)
        # 다른 훅 · 다른 키는 그대로(앞에)
        self.assertEqual(data['hooks']['SessionStart'][0]['hooks'][0]['command'], 'echo other-start')
        self.assertEqual(data['hooks']['Stop'][0], {'matcher': '', 'hooks': [{'type': 'command', 'command': 'echo other-stop'}]})
        self.assertEqual((data['env'], data['theme']), ({'EDITOR': 'vim'}, 'dark'))
        conf = os.path.join(self.mh, 'conf', 'memdb.conf')
        self.assertEqual(stat.S_IMODE(os.stat(conf).st_mode), 0o600)
        self.assertTrue(os.path.isfile(os.path.join(self.mh, 'conf', 'memdb_roots')))
        self.assertIn('PG: 접속 됨', out)
        self.assertIn('<!-- memdb-kit:begin -->', out, '규칙 조각은 출력만')
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'CLAUDE.md')))
        # 두 번째 설치: 멱등 — settings.json 그대로
        with open(self.settings, 'rb') as f:
            s1 = f.read()
        rc, out, err = self.install()
        self.assertEqual(rc, 0, out + err)
        self.assertIn('이미 6개 모두 있음', out)
        with open(self.settings, 'rb') as f:
            self.assertEqual(f.read(), s1)

    def run_cmd(self, ev, inp, cwd=None):
        cmd = self.ours(self.settings_json())[ev][0]['command']
        env = clean_env(self.home, CLAUDE_PROJECT_DIR=cwd or self.proj)
        p = subprocess.run(['bash', '-c', cmd], input=json.dumps(dict(inp, hook_event_name=ev)).encode(),
                           capture_output=True, env=env, cwd=cwd or self.proj, timeout=15)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return p.stdout.decode('utf-8', 'replace')

    def memdb(self, *args, stdin=None):
        p = subprocess.run([os.path.join(self.mh, 'bin', 'memdb'), *args], input=(stdin or '').encode(),
                           capture_output=True, env=clean_env(self.home), cwd=self.proj, timeout=60)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def test_3_hooks_six_events(self):
        rc, out, err = self.memdb('add', '--kind', 'todo', '--title', '설치 시험 열린 할 일', '--path', self.proj)
        self.assertEqual(rc, 0, err)
        sid = 'kittest-' + uuid.uuid4().hex[:8]
        tp = os.path.join(self.tmp, sid + '.jsonl')
        with open(tp, 'w') as f:
            f.write(json.dumps({'type': 'user', 'uuid': str(uuid.uuid4()), 'timestamp': '2026-12-17T01:00:00Z',
                                'message': {'role': 'user', 'content': '설치 시험 첫 입력'}}, ensure_ascii=False,
                               separators=(',', ':')) + '\n')      # Claude Code transcript 꼴(공백 없음)
        base = {'session_id': sid, 'cwd': self.proj, 'transcript_path': tp}
        out = self.run_cmd('SessionStart', dict(base, source='startup'))
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertTrue(ctx.startswith('[memdb 상태 — ws.proj · '), ctx[:80])
        self.assertIn('설치 시험 열린 할 일', ctx)
        self.assertEqual(self.run_cmd('UserPromptSubmit', dict(base, prompt='보통 입력')), '')
        out = self.run_cmd('PreCompact', dict(base, trigger='auto'))
        self.assertIn('## 현재 상태', out)
        self.assertIn('## 끝난 일', out)
        summary = '요약\n## 현재 상태\n- 설치 시험 상태\n## 결정\n- 없음\n## 할 일\n- 설치 시험 새 할 일\n## 끝난 일\n- 없음\n'
        self.assertEqual(self.run_cmd('PostCompact', dict(base, trigger='auto', compact_summary=summary)), '')
        out = self.run_cmd('UserPromptSubmit', dict(base, prompt='요약 뒤 첫 입력'))
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertIn('설치 시험 상태', ctx, '요약 뒤 첫 입력에 갱신된 상태')
        self.assertIn('설치 시험 새 할 일', ctx)
        self.assertEqual(self.run_cmd('Stop', base), '')
        self.assertEqual(self.run_cmd('SessionEnd', base), '')
        import psycopg2
        with psycopg2.connect(self.dsn) as c, c.cursor() as cur:
            # 0.7.0: 첫 SessionStart 가 주 1회 위생을 분리된 백그라운드로 띄운다(event bg-hygiene, 같은 세션 id) —
            # 도는 때가 정해지지 않으므로 훅 이벤트 순서에서는 빼고 본다
            cur.execute("select event, ok from mem.hook_events where session_id = %s and event not like 'bg-%%' "
                        "order by id", (sid,))
            evs = cur.fetchall()
            cur.execute("select count(*) from mem.items where session_id = %s and kind = 'raw'", (sid,))
            n_raw = cur.fetchone()[0]
        self.assertEqual([e for e, _ in evs], ['SessionStart', 'UserPromptSubmit', 'PreCompact', 'PostCompact',
                                               'UserPromptSubmit', 'Stop', 'SessionEnd'])
        self.assertTrue(all(ok for _, ok in evs), evs)
        self.assertGreaterEqual(n_raw, 1, '사람 입력 원문 추출')
        # 범위 밖 폴더에서 연 세션은 아무것도 하지 않는다
        other = os.path.join(self.tmp, 'outside')
        os.makedirs(other, exist_ok=True)
        self.assertEqual(self.run_cmd('SessionStart', dict(base, session_id=sid + 'x', source='startup', cwd=other),
                                      cwd=other), '')

    def test_4_claude_md(self):
        fp = os.path.join(self.home, '.claude', 'CLAUDE.md')
        with open(fp, 'w', encoding='utf-8') as f:
            f.write('# 내 규칙\n- 기존 줄\n')
        for _ in range(2):
            rc, out, err = self.install('--write-claude-md')
            self.assertEqual(rc, 0, out + err)
        with open(fp, encoding='utf-8') as f:
            text = f.read()
        self.assertTrue(text.startswith('# 내 규칙\n- 기존 줄\n'))
        self.assertEqual(text.count('<!-- memdb-kit:begin -->'), 1)
        self.assertEqual(text.count('<!-- memdb-kit:end -->'), 1)

    def test_5_uninstall(self):
        rc, out, err = self.sh('uninstall.sh', '--home', self.mh)
        self.assertEqual(rc, 0, out + err)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr)
        with open(self.settings, 'rb') as f:
            after = f.read()
        self.assertEqual(json.loads(after), json.loads(BEFORE), '내용이 설치 전과 다름')
        self.assertEqual(after, BEFORE, '바이트까지 설치 전과 같아야 함(설치 전 백업으로 되돌림)')
        self.assertTrue(kt.db_exists(self.db), '--drop-db 없이 DB 를 지움')
        rc, out, err = self.sh('uninstall.sh', '--home', self.mh)
        self.assertIn('이 memdb 의 훅 없음', out)
        rc, out, err = self.sh('uninstall.sh', '--home', self.mh, '--drop-db')
        self.assertNotEqual(rc, 0, '확인 없이 DB 를 지우면 안 됨')
        self.assertTrue(kt.db_exists(self.db))
        rc, out, err = self.sh('uninstall.sh', '--home', self.mh, '--drop-db', '--yes')
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(kt.db_exists(self.db))
        with open(self.settings, 'rb') as f:
            self.assertEqual(f.read(), BEFORE)


class InstallEdges(unittest.TestCase):
    """settings.json 이 없을 때 · JSON 이 깨졌을 때 · 같은 묶음에 다른 훅이 섞였을 때."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='memdbkit-edge-'))
        self.home = os.path.join(self.tmp, 'home')
        os.makedirs(os.path.join(self.home, '.claude'))
        self.settings = os.path.join(self.home, '.claude', 'settings.json')
        self.mh = os.path.join(self.tmp, 'mh')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_helper(self, *args):
        p = subprocess.run([PY, os.path.join(KIT, 'lib', 'memdb_install.py'), *args], capture_output=True, text=True,
                           env=clean_env(self.home), timeout=120)
        return p.returncode, p.stdout, p.stderr

    def test_no_settings_file(self):
        rc, out, err = self.run_helper('install', '--home', self.mh, '--no-db', '--workspace',
                                       os.path.join(self.home, 'Workspace'))
        self.assertEqual(rc, 0, out + err)
        with open(self.settings) as f:
            data = json.load(f)
        self.assertEqual(len(data['hooks']), 6)
        self.assertEqual(stat.S_IMODE(os.stat(self.settings).st_mode), 0o600)
        rc, out, err = self.run_helper('uninstall', '--home', self.mh)
        self.assertEqual(rc, 0, out + err)
        with open(self.settings) as f:
            self.assertEqual(json.load(f), {})

    def test_broken_json_untouched(self):
        with open(self.settings, 'w') as f:
            f.write('{"hooks": {,}')
        rc, out, err = self.run_helper('install', '--home', self.mh, '--no-db')
        self.assertEqual(rc, 2, out + err)
        self.assertIn('JSON 이 아님', out + err)
        with open(self.settings) as f:
            self.assertEqual(f.read(), '{"hooks": {,}')
        self.assertFalse(os.path.exists(self.mh), '점검 실패인데 파일을 만듦')

    def test_mixed_group(self):
        """같은 묶음에 다른 훅과 memdb 훅이 함께 있으면(손으로 합친 경우) memdb 것만 뺀다."""
        sys.path.insert(0, os.path.join(KIT, 'lib'))
        import memdb_install as mi
        cmd = mi.hook_command(PY, self.mh)
        data = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'echo a'},
                                              {'type': 'command', 'command': cmd}]}]}}
        new, removed = mi.remove_hooks(data, self.mh)
        self.assertEqual(removed, ['Stop'])
        self.assertEqual(new, {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'echo a'}]}]}})
        added, evs = mi.add_hooks(new, PY, self.mh)
        self.assertEqual(len(evs), 6)
        again, evs2 = mi.add_hooks(added, PY, self.mh)
        self.assertEqual((again, evs2), (added, []))


if __name__ == '__main__':
    unittest.main()
