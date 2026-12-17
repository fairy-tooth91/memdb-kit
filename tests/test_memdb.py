#!/usr/bin/env python3
"""memdb 판정 기준(docs/DESIGN.md 5절 1–9 · 7절 10–17 · 8절 18–22 · 9절 24–28 · 10절 30–33 · 35 · 36 · 11절 37–39 · 12절 41–46)
+ 검토 결함 재현 시험.

실행: python3 tests/test_memdb.py -v
      관리 접속은 MEMDB_TEST_ADMIN_DSN(기본 "dbname=postgres", 예 "host=/var/run/postgresql dbname=postgres").
      그 역할에 CREATEDB 권한이 있어야 한다.

이 시험은 실제 DB · 설정 · 워크스페이스를 건드리지 않는다:
- 임시 DB claude_mem_kittest_<pid>_<임의> 를 만들어 스키마를 넣고 끝나면 DROP 한다(kit_testlib)
- 임시 폴더(SCR) 안에 가짜 워크스페이스(SCR/Workspace: proj · proj/client · team · lab …)와 MEMDB_HOME 을 둔다
- 설정은 환경 변수로만 준다(MEMDB_DSN · MEMDB_WORKSPACE · MEMDB_ROOTS_FILE · MEMDB_INJECT · MEMDB_TOPICS_FILE …)

기본 범위 파일은 「워크스페이스 최상위 · proj · proj 아래 전부」(ws · ws.proj · ws.proj.*), 기본 주입은 끔
(MEMDB_INJECT=0 — 기록만). 주입을 보는 시험은 run_hook(env={'MEMDB_INJECT_SWITCH': 파일}) 로 「주입할 path 목록」
(한 줄에 ltree 하나)을 주고, run_hook 이 그것을 그 path 들만 든 범위 파일 + MEMDB_INJECT=1 로 바꾼다(hook_env).
"""

import datetime as dt
import glob
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import psycopg2

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kit_testlib as kt  # noqa: E402

KIT = kt.KIT
HOOK = os.path.join(KIT, 'hooks', 'memdb_hook.py')
MEMDB = os.path.join(KIT, 'bin', 'memdb')
LIB = os.path.join(KIT, 'lib')
PY = sys.executable
SCR = os.path.realpath(tempfile.mkdtemp(prefix='memdbtest-'))
WSD = os.path.join(SCR, 'Workspace')                 # 가짜 워크스페이스 최상위(path 'ws')
HOME_D = os.path.join(SCR, 'memdb-home')             # 가짜 MEMDB_HOME(설정 파일 없음 — 환경 변수만)
LOG_DIR = os.path.join(SCR, 'log')
BACKUP_DIR = os.path.join(SCR, 'backup')
ERR_LOG = os.path.join(LOG_DIR, 'hook-errors.log')
TESTDB = kt.new_db_name()
TEST_DSN = kt.dsn_for(TESTDB)
HOOK_PATH = 'ws.proj.memdbtest_tmp'
CLI_PATH = 'ws.memdbtest_tmp'
EXT_PATH = 'ext.memdbtest_tmp'                        # 워크스페이스 밖 — 토픽 사전이 없는 path
CWD_PROJ = os.path.join(WSD, 'proj', 'claude-sessions')   # 훅의 첫 추정 path = ws.proj
PROJ_SUB = os.path.join(WSD, 'proj', 'client')       # claude-sessions 없는 하위 폴더
for _d in (CWD_PROJ, PROJ_SUB, os.path.join(WSD, 'claude-sessions'), HOME_D, LOG_DIR):
    os.makedirs(_d, exist_ok=True)
NO_ROOTS = os.path.join(SCR, 'no_such_memdb_roots')
DEFAULT_ROOTS = os.path.join(SCR, 'memdb_roots_default')
with open(DEFAULT_ROOTS, 'w') as _f:
    _f.write(f'# 시험 기본 범위\n{WSD}\n{WSD}/proj/**\n')
TOPICS_FILE = os.path.join(SCR, 'topics.json')
TEST_SEED = {
    'ws.proj': [['access-rule', ['접근규칙', 'access rule']], ['arch', ['아키텍처', '설계', 'architecture']],
                ['audit', []], ['docs', ['문서']], ['feature', ['기능']], ['net-access', []],
                ['net-conn', ['net 접속', 'net연결']], ['infra-sizing', ['인프라', '사이징', '부하']], ['mcp', []],
                ['meeting', ['회의', '회의록']], ['openvpn', ['ovpn']], ['ops', ['운영']], ['setup', ['설정']]],
    'ws': [['docs', ['문서']], ['guide', ['가이드']], ['network', ['네트워크', 'mss']], ['plugin', ['플러그인']],
           ['security', ['보안']], ['session', ['세션', 'memdb', '기억저장소']], ['tools', ['도구']]],
}
with open(TOPICS_FILE, 'w', encoding='utf-8') as _f:
    json.dump(TEST_SEED, _f, ensure_ascii=False)
with open(os.path.join(WSD, 'proj', 'claude-sessions', 'HISTORY_arch.md'), 'w', encoding='utf-8') as _f:
    _f.write('# arch — 구조 결정 기록\n\n## 2026-12-01 첫 결정\n- 시험\n')

# 하위 프로세스(훅 · 명령)와 이 프로세스의 memdb_core 가 모두 이 값을 쓴다(memdb_core 를 import 하기 전에)
os.environ.update({
    'MEMDB_HOME': HOME_D, 'MEMDB_CONF': os.path.join(SCR, 'no_such_memdb.conf'), 'MEMDB_DSN': TEST_DSN,
    'MEMDB_WORKSPACE': WSD, 'MEMDB_WS_LABEL': 'ws', 'MEMDB_ROOTS_FILE': DEFAULT_ROOTS, 'MEMDB_INJECT': '0',
    'MEMDB_TOPICS_FILE': TOPICS_FILE, 'MEMDB_LOG_DIR': LOG_DIR, 'MEMDB_BACKUP_DIR': BACKUP_DIR,
    'MEMDB_NOISE_PREFIXES': '[자동 저장]|[알림 훅',
    # 12절 3·4: 시험 훅의 SessionStart 가 위생 · 따라잡기 백그라운드를 띄우지 않게(C45 · C46 만 켠다)
    'MEMDB_BG': 'off',
})
for _k in ('MEMDB_PGHOST', 'MEMDB_DBNAME', 'MEMDB_PG_START'):
    os.environ.pop(_k, None)

sys.path.insert(0, LIB)
import memdb_core as mc  # noqa: E402


def db():
    c = psycopg2.connect(TEST_DSN)
    c.autocommit = True
    return c


def q(sql, args=()):
    with db() as c, c.cursor() as cur:
        cur.execute(sql, args)
        try:
            return cur.fetchall()
        except psycopg2.ProgrammingError:
            return None


def cleanup():
    with db() as c, c.cursor() as cur:
        cur.execute("""delete from mem.items where path <@ %s::ltree or path <@ %s::ltree or path <@ %s::ltree""",
                    (HOOK_PATH, CLI_PATH, EXT_PATH))
        cur.execute("delete from mem.topics where path <@ %s::ltree", (EXT_PATH,))
        cur.execute("delete from mem.tasks where to_path <@ %s::ltree or to_path <@ %s::ltree", (HOOK_PATH, CLI_PATH))
        cur.execute("delete from mem.inbox where to_path <@ %s::ltree or to_path <@ %s::ltree", (HOOK_PATH, CLI_PATH))
        cur.execute("delete from mem.notes where path <@ %s::ltree or path <@ %s::ltree", (HOOK_PATH, CLI_PATH))
        cur.execute("delete from mem.topics where path <@ %s::ltree or path <@ %s::ltree", (HOOK_PATH, CLI_PATH))
        # 시험 세션이 남긴 항목은 path 와 상관없이(세션 행이 먼저 지워져 훅이 실 path 에 쓴 경우까지) 지운다
        cur.execute("delete from mem.items where session_id like 'memdbtest-%'")
        cur.execute("delete from mem.sessions where session_id like 'memdbtest-%'")
        cur.execute("delete from mem.hook_events where session_id like 'memdbtest-%'")
        cur.execute("delete from mem.synonyms where term like 'memdbtest%' or canon like 'memdbtest%'")


SETUP_DONE = False


def setUpModule():
    global SETUP_DONE
    kt.create_db(TESTDB)
    SETUP_DONE = True
    print(f'\n[시험 DB {TESTDB} · 임시 폴더 {SCR}]', file=sys.stderr)


def tearDownModule():
    # setUpModule 이 안 돈 경우(모듈을 import 해서 쓴 때)는 DB 를 건드리지 않는다 — 다른 프로세스의 DB 일 수 있다
    if SETUP_DONE:
        kt.drop_db(TESTDB)
    shutil.rmtree(SCR, ignore_errors=True)


def log_tail_since(n0):
    if not os.path.exists(ERR_LOG):
        return []
    with open(ERR_LOG, 'rb') as f:
        f.seek(n0)
        return f.read().decode('utf-8', 'replace').splitlines()


def log_size():
    return os.path.getsize(ERR_LOG) if os.path.exists(ERR_LOG) else 0


def ltree_dir(lt):
    """ltree → 폴더(ws → WSD, ext.a.b → /a/b)."""
    labels = lt.split('.')
    if labels[0] == 'ws':
        return os.path.join(WSD, *labels[1:])
    return '/' + '/'.join(labels[1:])


def _ltree_lines(fp):
    try:
        with open(fp, encoding='utf-8') as f:
            return [x.split('#', 1)[0].strip() for x in f.read().splitlines() if x.split('#', 1)[0].strip()]
    except OSError:
        return []


def hook_env(env=None):
    """run_hook 의 환경. env 의 MEMDB_INJECT_SWITCH(주입할 ltree 목록 파일)는 이 패키지의 설정으로 바꾼다:
    - 스위치가 없거나 비었고 MEMDB_ROOTS_FILE 도 안 줬으면: 기본 범위 · 주입 끔(MEMDB_INJECT=0)
    - 스위치에 path 가 있으면: 그 path 들(정확히)만 든 범위 파일 + 주입 켬(준 MEMDB_ROOTS_FILE 내용도 합친다)
    - MEMDB_ROOTS_FILE 만 줬으면: 그 파일 그대로 + 주입 켬"""
    e = dict(os.environ)
    e.pop('CLAUDE_PROJECT_DIR', None)
    env = dict(env or {})
    sw = env.pop('MEMDB_INJECT_SWITCH', None)
    roots = env.get('MEMDB_ROOTS_FILE')
    paths = _ltree_lines(sw) if sw else []
    if paths:
        body = ''
        if roots and os.path.isfile(roots):
            with open(roots, encoding='utf-8') as f:
                body = f.read().rstrip('\n') + '\n'
        body += ''.join(ltree_dir(p) + '\n' for p in paths)
        fp = os.path.join(SCR, 'roots_from_switch_' + uuid.uuid4().hex[:8])
        with open(fp, 'w', encoding='utf-8') as f:
            f.write(body)
        env['MEMDB_ROOTS_FILE'] = fp
        env['MEMDB_INJECT'] = '1'
    elif roots:
        env['MEMDB_INJECT'] = '1'
    else:
        env['MEMDB_INJECT'] = '0'
    e.update(env)
    return e


def run_hook(inp, env=None, timeout=10):
    e = hook_env(env)
    t0 = time.monotonic()
    p = subprocess.run([PY, HOOK], input=json.dumps(inp).encode(), capture_output=True, env=e,
                       cwd=inp.get('cwd') or CWD_PROJ, timeout=timeout)
    return p.returncode, p.stdout.decode('utf-8', 'replace'), time.monotonic() - t0


def memdb(*args, stdin=None, env=None):
    e = dict(os.environ)
    for k in ('CLAUDE_SESSION_ID', 'MEMDB_SESSION'):   # 바깥 세션 id 로 sessions(current_topic 등)를 건드리지 않게
        e.pop(k, None)
    if env:
        e.update(env)
    p = subprocess.run([PY, MEMDB, *args], input=(stdin or '').encode(), capture_output=True, env=e,
                       cwd=WSD, timeout=600)
    return p.returncode, p.stdout.decode(), p.stderr.decode()


def new_sid(tag):
    return f'memdbtest-{tag}-{uuid.uuid4().hex[:8]}'


def register(sid, path=HOOK_PATH, transcript=None):
    q("""insert into mem.sessions(session_id, path, cwd, transcript, last_seen_at)
         values (%s, %s::ltree, %s, %s, now())""", (sid, path, CWD_PROJ, transcript))


def last_event(sid, ev):
    r = q("""select ok, note, ms from mem.hook_events where session_id = %s and event = %s
             order by id desc limit 1""", (sid, ev))
    return r[0] if r else None


# ---------------------------------------------------------------- transcript 만들기

def j(d):
    return json.dumps(d, ensure_ascii=False, separators=(',', ':'))


def tl_user(text, u=None, ts='2026-12-16T03:00:00Z'):
    return j({'type': 'user', 'uuid': u or str(uuid.uuid4()), 'timestamp': ts,
              'message': {'role': 'user', 'content': text}})


def tl_tool_result():
    return j({'type': 'user', 'uuid': str(uuid.uuid4()), 'timestamp': '2026-12-16T03:00:00Z',
              'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'x', 'content': 'ok'}]}})


def tl_tool(name, inp, ts='2026-12-16T03:00:00Z'):
    return j({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'timestamp': ts,
              'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 't', 'name': name, 'input': inp}]}})


def tl_text(text):
    return j({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'timestamp': '2026-12-16T03:00:00Z',
              'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}})


FOUR = """앞 요약 본문 — 사용자 원문: "그대로 인용"
## 현재 상태
- {ctx}
## 결정
- {dec} — 이유: 시험 — 정한 사람: 사용자
## 할 일
- {todo1} #12345
- {todo2}
## 끝난 일
- {done}
"""


# ================================================================ 판정 기준 1–9

class C1_Schema(unittest.TestCase):
    def test_schema_twice(self):
        for i in range(2):
            p = subprocess.run(['psql', '-d', TEST_DSN, '-v', 'ON_ERROR_STOP=1', '-q',
                                '-f', kt.SCHEMA], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f'{i + 1}번째 적용 실패: {p.stderr}')
            self.assertNotIn('ERROR', p.stderr)


class C2_C3_C4_Cli(unittest.TestCase):
    def add(self, kind, title, **kw):
        args = ['add', '--kind', kind, '--title', title, '--path', CLI_PATH]
        for k, v in kw.items():
            args += [f'--{k}', v]
        rc, out, err = memdb(*args)
        self.assertEqual(rc, 0, err)
        m = re.match(r'#(\d+)', out.strip())
        self.assertTrue(m, out)
        return int(m.group(1))

    def find(self, *args):
        rc, out, err = memdb('find', *args, '--path', CLI_PATH)
        self.assertEqual(rc, 0, err)
        return out.strip().splitlines()

    def test_c2_find(self):
        tok = 'zq' + uuid.uuid4().hex[:6]
        a = self.add('fact', f'{tok} 시험서버점검 기록')
        b = self.add('decision', f'{tok} 링크 MSS 1360 으로')
        c = self.add('todo', f'{tok} 끝낼 일 서버')
        hits = lambda lines: {int(m.group(1)) for x in lines for m in [re.match(r'#(\d+) ', x)] if m}
        self.assertEqual(hits(self.find(tok, '서버')), {a, c}, '한글 두 글자 「서버」 부분 일치')
        self.assertEqual(hits(self.find(tok, 'mss')), {b}, '소문자 mss → MSS')
        self.assertEqual(hits(self.find(tok, 'MSS')), {b})
        self.assertEqual(hits(self.find(tok.upper(), 'MsS')), {b}, '대소문자 섞음')
        rc, out, err = memdb('done', str(c), '--result', '시험 끝')
        self.assertEqual(rc, 0, err)
        self.assertNotIn(c, hits(self.find(tok)), 'done 은 기본 find 에 안 나옴')
        self.assertIn(c, hits(self.find(tok, '--history')), 'done 은 --history 에 나옴')

    def test_c3_find_lines(self):
        tok = 'zr' + uuid.uuid4().hex[:6]
        for i in range(8):
            self.add('decision', f'{tok} 아주 긴 제목 ' + '가나다라마바사아자차카타파하 ' * 12 + str(i),
                     issue='#10001', date=f'2026-12-{i + 1:02d}')
        lines = self.find(tok)
        items = [x for x in lines if x.startswith('#')]
        self.assertEqual(len(items), 5, lines)
        for x in lines:
            self.assertLessEqual(len(x), 160, x)
        for x in items:
            self.assertRegex(x, r'^#\d+ \d{2}-\d{2} decision/active ', x)

    def test_c4_state(self):
        ctx = self.add('context', '시험 지금 상태', body='본문 ' * 5000)
        todos = [self.add('todo', f'열린 할 일 {i} ' + '길게 ' * 30) for i in range(20)]
        self.add('decision', '최근 결정 하나')
        rc, out, err = memdb('state', '--path', CLI_PATH)
        self.assertEqual(rc, 0, err)
        out = out.rstrip('\n')
        self.assertLessEqual(len(out), 4000, len(out))
        self.assertIn('열린 할 일', out)
        self.assertIn(f'#{todos[-1]} ', out, '열린 todo 가 들어 있음')
        self.assertIn(f'#{ctx}', out)
        # 7절 2: 머리 · 꼬리(꼬리는 잘리지 않음)
        self.assertRegex(out.split('\n', 1)[0], r'^\[memdb 상태 — ' + re.escape(CLI_PATH) +
                         r' · \d{4}-\d{2}-\d{2} \d{2}:\d{2}\]$')
        self.assertEqual(out.splitlines()[-1], mc.state_footer(CLI_PATH))
        for mx in ('300', '1000', '2500'):
            rc, o2, err = memdb('state', '--path', CLI_PATH, '--max', mx)
            o2 = o2.rstrip('\n')
            self.assertLessEqual(len(o2), int(mx), mx)
            self.assertTrue(o2.endswith(mc.state_footer(CLI_PATH)), (mx, o2[-100:]))


N_MOD5 = 4      # C5: proj 아래 claude-sessions 를 가진 모듈 수


def make_import_tree():
    """C5: 가짜 워크스페이스에 claude-sessions 저장본(최상위 · proj · 모듈 N_MOD5 곳)을 만든다(.md 아닌 파일도 섞음).
    반환 (가져올 폴더 목록, claude-sessions 폴더 목록)."""
    base = os.path.join(WSD, 'imp5')
    sdirs = []
    for rel in ['.', 'proj'] + [f'proj/mod{i}' for i in range(N_MOD5)]:
        d = os.path.normpath(os.path.join(base, rel, 'claude-sessions'))
        os.makedirs(os.path.join(d, 'details'), exist_ok=True)
        os.makedirs(os.path.join(d, 'verify-harness'), exist_ok=True)
        with open(os.path.join(d, 'SESSION_SUMMARY.md'), 'w', encoding='utf-8') as f:
            f.write(f'# 세션 요약 {rel}\n\n## 2026-12-10 작업\n- 한 일 {rel}\n\n### 결정\n- 결정 {rel} #12345\n'
                    f'\n## 2026-12-12 다음 작업\n- 할 일 {rel}\n')
        with open(os.path.join(d, 'HISTORY_docs.md'), 'w', encoding='utf-8') as f:
            f.write(f'# 문서 기록\n\n## 12-01 문서 정리\n- {rel}\n')
        with open(os.path.join(d, 'details', '2026-12-10.md'), 'w', encoding='utf-8') as f:
            f.write(f'## 원문\n- 사용자 원문 {rel}\n')
        with open(os.path.join(d, 'verify-harness', 'run.log'), 'w') as f:
            f.write('## 이것은 md 가 아님\n')
        with open(os.path.join(d, 'notes.txt'), 'w') as f:
            f.write('# md 아님\n')
        sdirs.append(d)
    return [os.path.join(base, 'claude-sessions'), os.path.join(base, 'proj')], sdirs


class C5_Import(unittest.TestCase):
    def test_import_twice(self):
        dirs, made = make_import_tree()
        rc1, out1, err1 = memdb('import', *dirs)
        self.assertEqual(rc1, 0, err1)
        n1 = q('select count(*) from mem.items')[0][0]
        rc2, out2, err2 = memdb('import', *dirs)
        self.assertEqual(rc2, 0, err2)
        n2 = q('select count(*) from mem.items')[0][0]
        print(f'\n  import 1: {out1.strip()}\n  import 2: {out2.strip()}', file=sys.stderr)
        self.assertEqual(n1, n2, '두 번째 import 에서 항목 수가 늘었다')
        self.assertRegex(out2, r'새로 0,')
        # 모든 claude-sessions(.md 있는 곳)가 들어갔나
        sdirs = mc.find_session_dirs(dirs[1]) + [dirs[0]]
        self.assertEqual(sorted(sdirs), sorted(made))
        missing = []
        for sd in sdirs:
            mds = glob.glob(sd + '/**/*.md', recursive=True)
            if not mds:
                continue
            r = q("select count(*) from mem.items where source like %s", (sd.replace('_', '\\_') + '/%',))
            if r[0][0] == 0:
                missing.append(sd)
        print(f'  claude-sessions 폴더 {len(sdirs)}곳(proj {len(sdirs) - 1} + 최상위 1)', file=sys.stderr)
        self.assertEqual(missing, [])
        self.assertEqual(len(sdirs) - 1, N_MOD5 + 1)
        bad = q(r"""select count(*) from mem.items where source like '%%/claude-sessions/%%'
                    and source !~ '\.md:\d+$'""")[0][0]
        self.assertEqual(bad, 0, '.md 아닌 파일이 들어갔다')
        vh = q(r"""select count(*) from mem.items where source like '%%/verify-harness/%%'""")[0][0]
        self.assertEqual(vh, 0)
        kinds = dict(q("select kind, count(*) from mem.items where path <@ 'ws.imp5' group by 1"))
        self.assertEqual(kinds.get('context'), len(made), kinds)          # 파일마다 최신 날짜 절 하나
        self.assertTrue(kinds.get('history') and kinds.get('raw') and kinds.get('summary'), kinds)


class C6_Hooks(unittest.TestCase):
    def test_all_events(self):
        sid = new_sid('c6')
        tp = os.path.join(SCR, sid + '.jsonl')
        with open(tp, 'w') as f:
            f.write('\n'.join([
                tl_user('첫 지시 서버 점검 #10001'),
                tl_tool_result(),
                tl_tool('Edit', {'file_path': WSD + '/proj/x.go', 'old_string': 'a', 'new_string': 'b'}),
                tl_tool('Bash', {'command': 'go build ./...\necho 2번째 줄'}),
                tl_text('답'),
                tl_user('<system-reminder>무시</system-reminder>두 번째 지시'),
            ]) + '\n')
        register(sid, transcript=tp)
        base = {'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp}
        for ev, extra in [('SessionStart', {'source': 'startup'}), ('UserPromptSubmit', {'prompt': 'hi'}),
                          ('PreCompact', {'trigger': 'auto'}), ('Stop', {}), ('SessionEnd', {})]:
            rc, out, el = run_hook({**base, 'hook_event_name': ev, **extra})
            self.assertEqual(rc, 0, ev)
            self.assertLess(el, 2.0, ev)
            ok = last_event(sid, ev)
            self.assertIsNotNone(ok, f'{ev} hook_events 기록 없음')
            self.assertTrue(ok[0], f'{ev}: {ok}')
            if ev == 'PreCompact':
                self.assertIn('## 현재 상태', out)
                self.assertIn('## 끝난 일', out)
                self.assertIn('사용자의 원문 지시와 정정은 요약 본문에 그대로 인용한다.', out)
                self.assertLessEqual(len(out), 10000)
            else:
                self.assertEqual(out, '', f'{ev} 는 스위치 꺼짐에서 출력 없음')
        raws = q("select title, body from mem.items where session_id = %s and kind = 'raw' order by id", (sid,))
        titles = [r[0] for r in raws]
        self.assertTrue(any('첫 지시' in t for t in titles), titles)
        self.assertTrue(any(t.startswith('사람 입력: 두 번째 지시') for t in titles), titles)
        self.assertTrue(any(WSD + '/proj/x.go' in (r[1] or '') for r in raws))
        self.assertTrue(any((r[1] or '') == 'go build ./...' for r in raws), raws)
        self.assertEqual(q('select last_extract_line from mem.sessions where session_id = %s', (sid,))[0][0], 6)

        # PostCompact: 네 블록
        def post(summary):
            rc, out, el = run_hook({**base, 'hook_event_name': 'PostCompact', 'trigger': 'auto',
                                    'compact_summary': summary})
            self.assertEqual(rc, 0)
            return last_event(sid, 'PostCompact')

        ev = post(FOUR.format(ctx='C6 상태 1', dec='C6 결정', todo1='C6 할일 가', todo2='C6 할일 나', done='C6 다른 일'))
        self.assertTrue(ev[0], ev)
        g = lambda k, s: [r[0] for r in q("select title from mem.items where path = %s and kind = %s and status = %s",
                                          (HOOK_PATH, k, s))]
        self.assertEqual(g('context', 'active'), ['C6 상태 1'])
        self.assertEqual(g('decision', 'active'), ['C6 결정 — 이유: 시험 — 정한 사람: 사용자'])
        self.assertEqual(sorted(g('todo', 'open')), ['C6 할일 가 #12345', 'C6 할일 나'])
        self.assertEqual(g('done', 'active'), ['C6 다른 일'])
        self.assertEqual(len(g('summary', 'active')), 1)
        ev = post(FOUR.format(ctx='C6 상태 2', dec='C6 결정', todo1='C6 할일 가', todo2='C6 할일 다', done='C6 할일 나'))
        self.assertTrue(ev[0], ev)
        self.assertEqual(g('context', 'active'), ['C6 상태 2'])
        self.assertEqual(g('context', 'superseded'), ['C6 상태 1'])
        self.assertEqual(sorted(g('todo', 'open')), ['C6 할일 가 #12345', 'C6 할일 다'], '같은 제목 open 은 다시 안 넣음')
        self.assertEqual(g('todo', 'done'), ['C6 할일 나'], '끝난 일 → open todo 를 done')
        self.assertEqual(len(g('decision', 'active')), 1)
        self.assertIsNotNone(q('select last_compact_at from mem.sessions where session_id = %s', (sid,))[0][0])


class C7_DbDown(unittest.TestCase):
    def test_bad_socket(self):
        bad = os.path.join(SCR, 'no_socket_here')
        for ev in ('SessionStart', 'PreCompact', 'PostCompact', 'UserPromptSubmit', 'Stop'):
            n0 = log_size()
            rc, out, el = run_hook({'hook_event_name': ev, 'session_id': new_sid('c7'), 'cwd': CWD_PROJ,
                                    'source': 'startup', 'compact_summary': 'x'},
                                   env={'MEMDB_PGHOST': bad})
            lines = log_tail_since(n0)
            self.assertEqual(rc, 0, ev)
            self.assertLess(el, 2.0, f'{ev} {el:.2f}s')
            self.assertEqual(len(lines), 1, f'{ev}: {lines}')
            self.assertIn('DB 접속 실패', lines[0])
            print(f'\n  {ev}: {el:.2f}s · {lines[0][:110]}', file=sys.stderr, end='')


class C8_Backup(unittest.TestCase):
    def test_backup(self):
        before = set(glob.glob(BACKUP_DIR + '/claude_mem-*.dump'))
        m0 = q("select value from mem.meta where key = 'last_backup'")
        rc, out, err = memdb('backup')
        self.assertEqual(rc, 0, err)
        f = out.split(' (')[0].strip()
        self.assertTrue(os.path.isfile(f), out)
        p = subprocess.run(['pg_restore', '-l', f], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('TABLE DATA mem items', p.stdout)
        m1 = q("select value from mem.meta where key = 'last_backup'")
        self.assertNotEqual(m0, m1)
        self.assertGreaterEqual(dt.datetime.fromisoformat(m1[0][0]),
                                dt.datetime.now().astimezone() - dt.timedelta(minutes=2))
        if f not in before:          # 시험이 만든 dump 는 지운다(meta 는 tearDownModule 이 되돌림)
            os.remove(f)


class C9_InjectSwitch(unittest.TestCase):
    def test_switch(self):
        sid = new_sid('c9')
        register(sid)
        q("""insert into mem.items(path, kind, status, title, hash) values (%s::ltree, 'todo', 'open', 'C9 열린 할 일', %s)""",
          (HOOK_PATH, 'memdbtest-c9-' + sid))
        on = os.path.join(SCR, 'inject_on')
        with open(on, 'w') as f:          # 7절 1: 경로별 스위치 — 시험 path 를 적는다
            f.write(HOOK_PATH + '\n')
        base = {'session_id': sid, 'cwd': CWD_PROJ}
        for switch, expect in ((os.path.join(SCR, 'inject_off'), False), (on, True)):
            q("""insert into mem.inbox(to_path, body) values (%s::ltree, 'C9 알림')""", (HOOK_PATH,))
            env = {'MEMDB_INJECT_SWITCH': switch}
            for src in ('startup', 'compact', 'clear', 'resume'):
                rc, out, _ = run_hook({**base, 'hook_event_name': 'SessionStart', 'source': src}, env=env)
                self.assertEqual(rc, 0)
                if expect and src == 'compact':
                    self.assertEqual(out, '', '요약 뒤 주입은 SessionStart 가 아니라 다음 입력에서')
                elif expect:
                    d = json.loads(out)
                    ctx = d['hookSpecificOutput']['additionalContext']
                    self.assertEqual(d['hookSpecificOutput']['hookEventName'], 'SessionStart')
                    self.assertIn('C9 열린 할 일', ctx)
                    self.assertTrue(ctx.startswith(f'[memdb 상태 — {HOOK_PATH} · '), ctx[:80])
                    self.assertTrue(ctx.endswith(mc.state_footer(HOOK_PATH)), ctx[-120:])
                    self.assertLessEqual(len(ctx), 4000)
                else:
                    self.assertEqual(out, '', src)
            rc, out, _ = run_hook({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'x'}, env=env)
            self.assertEqual(rc, 0)
            if expect:
                d = json.loads(out)
                self.assertIn('C9 알림', d['hookSpecificOutput']['additionalContext'])
                rc, out, _ = run_hook({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'y'}, env=env)
                self.assertEqual(out, '', '알림이 없으면 출력 없음')
            else:
                self.assertEqual(out, '')
            q('delete from mem.inbox where to_path = %s::ltree', (HOOK_PATH,))


# ================================================================ 결함 재현

def load_hook_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('memdb_hook_t', HOOK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class D1_PostCompactHeadings(unittest.TestCase):
    """결함 1: 블록 제목이 조금만 달라도 그 블록을 경고 없이 버린다."""

    VARIANTS = [
        ('## 1. 현재 상태', '## 2. 결정', '## 3. 할 일', '## 4. 끝난 일'),
        ('## 현재상태', '## 결정', '## 할일', '## 끝난일'),
        ('## 현재 상태 (12-16)', '## 결정 (12-16)', '## 할 일 (12-16)', '## 끝난 일 (12-16)'),
        ('**현재 상태**', '**결정**', '**할 일:**', '**끝난 일**'),
        ('### 현재 상태:', '### 결정:', '### 할 일:', '### 끝난 일:'),
        ('## **현재 상태**', '## **결정**', '## **할 일**', '## **끝난 일**'),
        ('## 현재 상태 — 12-16', '## 결정 사항', '## 할 일 - 남은 것', '## 끝난 일'),
    ]

    def test_parse_blocks_unit(self):
        h = load_hook_module()
        for v in self.VARIANTS:
            s = f'본문\n{v[0]}\n- 상태 A\n{v[1]}\n- 결정 B\n{v[2]}\n- 할 일 C #10001\n{v[3]}\n- 끝 D\n'
            b = h.parse_blocks(s)
            self.assertEqual(b, {'현재 상태': ['상태 A'], '결정': ['결정 B'], '할 일': ['할 일 C #10001'],
                                 '끝난 일': ['끝 D']}, v)
        # 일감 번호로 시작하는 줄은 제목이 아니다
        b = h.parse_blocks('## 할 일\n#10001 남은 것\n- 둘째\n')
        self.assertEqual(b, {'할 일': ['#10001 남은 것', '둘째']})

    def test_hook_end_to_end(self):
        sid = new_sid('d1')
        register(sid)
        base = {'session_id': sid, 'cwd': CWD_PROJ, 'hook_event_name': 'PostCompact', 'trigger': 'auto'}
        prev = None
        for i, v in enumerate(self.VARIANTS):
            s = (f'요약 {i}\n{v[0]}\n- D1 상태 {i}\n{v[1]}\n- D1 결정 {i}\n{v[2]}\n- D1 할 일 {i}\n'
                 f'{v[3]}\n- 없음\n')
            rc, _, _ = run_hook({**base, 'compact_summary': s})
            self.assertEqual(rc, 0)
            ev = last_event(sid, 'PostCompact')
            self.assertTrue(ev[0], f'{v}: {ev}')
            act = q("""select title from mem.items where path = %s and kind = 'context' and status = 'active'""",
                    (HOOK_PATH,))
            self.assertEqual(act, [(f'D1 상태 {i}',)], f'{v}: context')
            if prev:
                self.assertEqual(q("select status from mem.items where path = %s and kind='context' and title = %s",
                                   (HOOK_PATH, prev))[0][0], 'superseded')
            prev = f'D1 상태 {i}'
            self.assertTrue(q("""select 1 from mem.items where path = %s and kind = 'todo' and status = 'open'
                                 and title = %s""", (HOOK_PATH, f'D1 할 일 {i}')), f'{v}: todo')
            self.assertTrue(q("""select 1 from mem.items where path = %s and kind = 'decision' and title = %s""",
                              (HOOK_PATH, f'D1 결정 {i}')), f'{v}: decision')

    def test_unrecognized_is_flagged(self):
        """그래도 못 알아본 제목이면 ok=false · 오류 로그 한 줄로 드러나야 한다(조용히 버리지 않음)."""
        sid = new_sid('d1b')
        register(sid)
        n0 = log_size()
        s = '요약\n## 지금 상황\n- 무언가\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- 없음\n'
        rc, _, _ = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'hook_event_name': 'PostCompact',
                             'trigger': 'auto', 'compact_summary': s})
        self.assertEqual(rc, 0)
        ev = last_event(sid, 'PostCompact')
        self.assertFalse(ev[0], ev)
        self.assertIn('블록 빠짐: 현재 상태', ev[1])
        self.assertEqual(len(log_tail_since(n0)), 1)
        self.assertIsNotNone(q("select 1 from mem.meta where key = 'last_error' and value like %s",
                               ('%블록 빠짐%',)))


class D2_PreCompactProgress(unittest.TestCase):
    """결함 2: PreCompact 추출이 시간 예산 때문에 영영 진전하지 못할 수 있다."""

    def precompact(self, sid, tp):
        n0 = log_size()
        rc, out, el = run_hook({'hook_event_name': 'PreCompact', 'trigger': 'auto', 'session_id': sid,
                                'cwd': CWD_PROJ, 'transcript_path': tp})
        self.assertEqual(rc, 0)
        lel = q('select last_extract_line from mem.sessions where session_id = %s', (sid,))[0][0]
        return el, lel, last_event(sid, 'PreCompact'), log_tail_since(n0)

    def human_uuids(self, sid):
        return [r[0] for r in q("""select source from mem.items where session_id = %s and kind = 'raw'
                                   and title like '사람 입력:%%'""", (sid,))]

    def test_random_order_growth(self):
        """무작위로 transcript 를 늘리고(마지막 줄을 반만 쓴 상태 포함) 무작위 때에 PreCompact.
        끝에 사람 입력이 하나도 빠지거나 겹치지 않아야 하고 last_extract_line 이 끝 줄이어야 한다."""
        seed = int(os.environ.get('MEMDB_SEED') or random.randrange(1 << 30))
        rnd = random.Random(seed)
        print(f'\n  seed={seed}', file=sys.stderr, end='')
        sid = new_sid('d2r')
        tp = os.path.join(SCR, sid + '.jsonl')
        register(sid, transcript=tp)
        open(tp, 'w').close()
        n_lines, humans, pending = 0, [], ''
        for step in range(25):
            with open(tp, 'a') as f:
                if pending:
                    f.write(pending)
                    pending = ''
                    n_lines += 1
                for _ in range(rnd.randrange(0, 400)):
                    r = rnd.random()
                    if r < 0.15:
                        t = f'D2 사람 {len(humans)} ' + '말' * rnd.randrange(1, 3000)
                        humans.append(t)
                        ln = tl_user(t)
                    elif r < 0.3:
                        ln = tl_tool('Bash', {'command': f'echo {rnd.random()}'})
                    elif r < 0.35:
                        ln = tl_tool('Edit', {'file_path': f'/x/{rnd.randrange(50)}.go'})
                    elif r < 0.55:
                        ln = tl_tool_result()
                    else:
                        ln = tl_text('응답 ' * rnd.randrange(1, 200))
                    f.write(ln + '\n')
                    n_lines += 1
                if rnd.random() < 0.3:       # 쓰는 중인 마지막 줄(개행 없음)
                    t = f'D2 사람 {len(humans)} 반쪽'
                    humans.append(t)
                    full = tl_user(t) + '\n'
                    cut = rnd.randrange(1, len(full) - 1)
                    f.write(full[:cut])
                    pending = full[cut:]
            for _ in range(rnd.choice([0, 1, 1, 2])):
                el, lel, ev, logs = self.precompact(sid, tp)
                self.assertLess(el, 2.0)
                self.assertTrue(ev[0], ev)
                self.assertEqual(logs, [], logs)
                self.assertLessEqual(lel, n_lines)
        if pending:
            with open(tp, 'a') as f:
                f.write(pending)
            n_lines += 1
        for _ in range(10):
            el, lel, ev, logs = self.precompact(sid, tp)
            if lel == n_lines:
                break
        self.assertEqual(lel, n_lines, f'seed={seed}')
        got = q("""select body from mem.items where session_id = %s and kind = 'raw' and title like '사람 입력:%%'""",
                (sid,))
        got = [r[0] for r in got]
        self.assertEqual(len(got), len(humans), f'seed={seed} 사람 입력 수')
        exp = sorted(mc.clip(h, 2000) for h in humans)
        self.assertEqual(sorted(got), exp, f'seed={seed}')

    def _big_transcript(self, path, n_human, human_len, n_bash, filler_bytes=0):
        with open(path, 'w') as f:
            if filler_bytes:
                chunk = tl_text('채움 ' * 2000) + '\n'
                for _ in range(filler_bytes // len(chunk.encode())):
                    f.write(chunk)
            for i in range(max(n_human, n_bash)):
                if i < n_human:
                    f.write(tl_user(f'D2 큰 {i} ' + '가' * human_len) + '\n')
                if i < n_bash:
                    f.write(tl_tool('Bash', {'command': f'echo {i} ' + 'x' * 190}) + '\n')
        with open(path, 'rb') as f:
            return sum(1 for _ in f)

    def test_heavy_write_progresses(self):
        """사람 입력 6000건(각 2000자) + Bash 20000건 — 매번 진전, 2초 안, 감시 타이머에 안 걸림."""
        sid = new_sid('d2h')
        tp = os.path.join(SCR, sid + '.jsonl')
        total = self._big_transcript(tp, 6000, 2100, 20000)
        register(sid, transcript=tp)
        prev, runs, trace = 0, 0, []
        while prev < total and runs < 60:
            el, lel, ev, logs = self.precompact(sid, tp)
            runs += 1
            trace.append((round(el, 2), lel, ev[2]))
            self.assertLess(el, 2.0, trace)
            self.assertEqual([x for x in logs if '시간 초과' in x], [], trace)
            self.assertGreater(lel, prev, f'진전 없음: {trace[-3:]} {ev}')
            prev = lel
        print(f'\n  줄 {total}, 실행 {runs}번, 처음 3번 {trace[:3]}', file=sys.stderr, end='')
        self.assertEqual(prev, total)
        self.assertEqual(len(self.human_uuids(sid)), 6000)

    def test_slow_write_then_recover(self):
        """쓰기가 막혀 예산을 넘는 경우: 감시 타이머 전에 오류(ok=false)로 끝나고, 다음 번에 이어서 진전."""
        sid = new_sid('d2s')
        tp = os.path.join(SCR, sid + '.jsonl')
        us = [str(uuid.uuid4()) for _ in range(200)]
        with open(tp, 'w') as f:
            for i, u in enumerate(us):
                f.write(tl_user(f'D2 느림 {i} ' + '나' * 1500, u=u) + '\n')
        register(sid, transcript=tp)
        h = load_hook_module()
        # 두 번째 묶음(약 100K자 = 66건 뒤)의 한 행과 같은 hash 를 다른 트랜잭션이 넣고 commit 하지 않음 → 그 쓰기가 막힌다
        blocker = psycopg2.connect(TEST_DSN)
        cur = blocker.cursor()
        hh = mc.item_hash('memdb-hook', 'human', HOOK_PATH, us[100])
        cur.execute("""insert into mem.items(path, kind, status, title, hash, session_id)
                       values (%s::ltree, 'raw', 'active', '막기', %s, %s)""", (HOOK_PATH, hh, sid + '-blk'))
        try:
            el, lel, ev, logs = self.precompact(sid, tp)
            print(f'\n  막힌 실행: {el:.2f}s · last_extract_line={lel} · ok={ev[0]} · {ev[1][:120]}',
                  file=sys.stderr, end='')
            self.assertLess(el, 2.0)
            self.assertEqual([x for x in logs if '시간 초과' in x], [], logs)
            self.assertFalse(ev[0], '막힌 쓰기는 오류로 기록돼야 한다')
            self.assertGreater(lel, 0, '앞 묶음은 commit 돼 진전해야 한다')
            self.assertLess(lel, 200)
        finally:
            blocker.rollback()
            blocker.close()
        el, lel2, ev, logs = self.precompact(sid, tp)
        self.assertTrue(ev[0], ev)
        self.assertEqual(lel2, 200)
        self.assertEqual(len(self.human_uuids(sid)), 200)

    def test_skip_cost_large_prefix(self):
        """이미 읽은 앞부분을 건너뛰는 비용: 큰 transcript 에서 마지막 줄만 새로 붙었을 때 진전하나."""
        sid = new_sid('d2k')
        tp = os.path.join(SCR, sid + '.jsonl')
        size_mb = int(os.environ.get('MEMDB_SKIP_MB') or 400)
        with open(tp, 'w') as f:
            line = tl_text('채움 ' * 500) + '\n'
            n = (size_mb << 20) // len(line.encode())
            f.write(line * n)
        register(sid, transcript=tp)
        q('update mem.sessions set last_extract_line = %s where session_id = %s', (n, sid))
        with open(tp, 'a') as f:
            f.write(tl_user('D2 마지막 새 입력') + '\n')
        t0 = time.monotonic()
        with open(tp, 'rb') as f:
            for _ in f:
                pass
        skip_s = time.monotonic() - t0
        el, lel, ev, logs = self.precompact(sid, tp)
        print(f'\n  {size_mb}MB · {n}줄 건너뛰기만 {skip_s:.2f}s(파이썬 단독) · 훅 {el:.2f}s · '
              f'last_extract_line {lel}/{n + 1} · {ev[1][:100]}', file=sys.stderr, end='')
        os.remove(tp)
        self.assertLess(el, 2.0)
        self.assertEqual(lel, n + 1, '큰 앞부분 건너뛰기에 예산을 다 써 진전 없음')


# ================================================================ 판정 기준(추가) 10–17 — 7절 운영 전환

def switch_file(name, text):
    p = os.path.join(SCR, name)
    with open(p, 'w') as f:
        f.write(text)
    return p


def ctx_of(out):
    if not out:
        return None
    return json.loads(out)['hookSpecificOutput']['additionalContext']


class C10_InjectPaths(unittest.TestCase):
    """10. 범위 파일에 proj 폴더(정확히)만 → proj루트 SessionStart 주입, 최상위 · 모듈은 범위 밖(기록 · 주입 없음).
    파일이 없거나 비었거나 주석뿐이면 모두 없음. MEMDB_INJECT=0 이면 기록만."""

    MOD = os.path.join(WSD, 'proj', 'commons', 'libcommon')
    CASES = [  # (이름, cwd, CLAUDE_PROJECT_DIR, 기대 path)
        ('proj루트', os.path.join(WSD, 'proj'), None, 'ws.proj'),
        ('최상위', WSD, None, 'ws'),
        ('모듈', MOD, None, 'ws.proj.commons.libcommon'),
        ('proj루트(PD, cwd 는 모듈)', MOD, os.path.join(WSD, 'proj'), 'ws.proj'),
    ]

    @classmethod
    def setUpClass(cls):
        os.makedirs(os.path.join(cls.MOD, 'claude-sessions'), exist_ok=True)   # 모듈은 자기 저장본 폴더를 가짐
        q("""insert into mem.items(path, kind, status, title, hash) values ('ws.proj', 'todo', 'open', 'C10 proj 할 일',
             'memdbtest-c10-todo') on conflict (hash) do nothing""")

    def run_case(self, cwd, pd, roots, src='startup', inject='1'):
        sid = new_sid('c10')
        env = {'MEMDB_ROOTS_FILE': roots}
        if pd:
            env['CLAUDE_PROJECT_DIR'] = pd
        e = hook_env(env)
        e['MEMDB_INJECT'] = inject
        t0 = time.monotonic()
        p = subprocess.run([PY, HOOK], input=json.dumps({'hook_event_name': 'SessionStart', 'source': src,
                                                         'session_id': sid, 'cwd': cwd}).encode(),
                           capture_output=True, env=e, cwd=cwd, timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertLess(time.monotonic() - t0, 2.0)
        r = q('select path::text, last_inject_at from mem.sessions where session_id = %s', (sid,))
        return p.stdout.decode(), r[0] if r else None, last_event(sid, 'SessionStart')

    def test_only_proj(self):
        roots = switch_file('roots_c10', f'# 시험 범위\n\n  {WSD}/proj   # proj루트만\n#{WSD}\n')
        for name, cwd, pd, exp_path in self.CASES:
            for src in ('startup', 'compact', 'clear', 'resume'):
                out, row, ev = self.run_case(cwd, pd, roots, src)
                if exp_path != 'ws.proj':
                    self.assertEqual(out, '', f'{name}/{src}')
                    self.assertIsNone(row, f'{name}/{src}: 범위 밖인데 기록됨')
                    self.assertIn(f'범위 밖 {exp_path}', ev[1])
                    continue
                self.assertEqual(row[0], exp_path, name)
                if src == 'compact':
                    self.assertEqual(out, '', f'{name}/compact: SessionStart 에서는 주입 안 함')
                    self.assertIn('source=compact', ev[1])
                else:
                    c = ctx_of(out)
                    self.assertIsNotNone(c, f'{name}/{src}: 주입 없음 · {ev}')
                    self.assertTrue(c.startswith('[memdb 상태 — ws.proj · '), c[:60])
                    self.assertIn('C10 proj 할 일', c)
                    self.assertLessEqual(len(c), 4000)
                    self.assertIsNotNone(row[1], 'last_inject_at 이 적혀야 함')
        # 주입을 끄면(MEMDB_INJECT=0) 기록만
        out, row, ev = self.run_case(os.path.join(WSD, 'proj'), None, roots, inject='0')
        self.assertEqual((out, row[0], row[1]), ('', 'ws.proj', None))
        self.assertIn('주입 대상 아님', ev[1])

    def test_no_file_or_empty(self):
        for roots in (os.path.join(SCR, 'no_such_roots'), switch_file('roots_c10_empty', ''),
                      switch_file('roots_c10_comments', f'# {WSD}/proj\n   # {WSD}\n\n')):
            for name, cwd, pd, exp_path in self.CASES:
                out, row, ev = self.run_case(cwd, pd, roots)
                self.assertEqual(out, '', f'{roots} {name}')
                self.assertIsNone(row, f'{roots} {name}')


def tl_boundary(ts):
    return j({'type': 'system', 'subtype': 'compact_boundary', 'uuid': str(uuid.uuid4()), 'timestamp': ts,
              'content': 'Conversation compacted', 'compactMetadata': {'trigger': 'auto', 'preTokens': 1}})


def utc_now_z(delta_s=0.0):
    t = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delta_s)
    return t.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def write_lines(path, lines, mode='a'):
    with open(path, mode) as f:
        for ln in lines:
            f.write(ln + '\n')


def n_lines(path):
    with open(path, 'rb') as f:
        return sum(1 for _ in f)


class C11_StopConcurrent(unittest.TestCase):
    """11. 같은 세션 Stop 을 동시에 띄워도 raw 중복 없음, 이어서 다시 띄우면 새 줄만. Stop · SessionEnd stdout 없음."""

    def spawn(self, inp, ev):
        e = hook_env()
        return subprocess.Popen([PY, HOOK], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=e, cwd=CWD_PROJ)

    def gen(self, rnd, k, state):
        out = []
        for _ in range(k):
            r = rnd.random()
            if r < 0.25:
                t = f'C11 사람 {state["h"]} ' + '말' * rnd.randrange(1, 1500)
                state['humans'].append(t)
                state['h'] += 1
                out.append(tl_user(t))
            elif r < 0.45:
                cmd = f'echo c11-{state["b"]}'
                state['bash'].append(cmd)
                state['b'] += 1
                out.append(tl_tool('Bash', {'command': cmd + '\n두 번째 줄'}))
            elif r < 0.55:
                fp = f'/c11/f{state["f"]}.go'
                state['files'].append(fp)
                state['f'] += 1
                out.append(tl_tool('Edit', {'file_path': fp}))
            elif r < 0.7:
                out.append(tl_tool_result())
            else:
                out.append(tl_text('응답 ' * rnd.randrange(1, 300)))
        return out

    def raws(self, sid):
        return q("""select id, title, body, source from mem.items where session_id = %s and kind = 'raw' order by id""",
                 (sid,))

    def check_no_dup(self, sid, state, complete):
        rows = self.raws(sid)
        humans = [r for r in rows if r[1].startswith('사람 입력:')]
        srcs = [r[3] for r in humans]
        self.assertEqual(len(srcs), len(set(srcs)), '사람 입력 중복')
        bodies = [r[2] for r in humans]
        self.assertEqual(len(bodies), len(set(bodies)), '사람 입력 본문 중복')
        cmds = [ln for r in rows if r[1].startswith('Bash 명령') for ln in (r[2] or '').split('\n')]
        self.assertEqual(len(cmds), len(set(cmds)), 'Bash 명령 중복')
        files = [ln for r in rows if r[1].startswith('바뀐 파일') for ln in (r[2] or '').split('\n')]
        self.assertEqual(len(files), len(set(files)), '바뀐 파일 중복')
        trunc = any(c.startswith('… (그 밖') for c in cmds)   # 한 항목 400개 상한(설계) — 넘으면 전수 비교 생략
        if complete:
            self.assertEqual(sorted(bodies), sorted(mc.clip(h, 2000) for h in state['humans']))
            if not trunc:
                self.assertEqual(sorted(cmds), sorted(state['bash']))
            self.assertEqual(sorted(files), sorted(state['files']))
        return rows

    def test_concurrent_random(self):
        seed = int(os.environ.get('MEMDB_SEED') or random.randrange(1 << 30))
        rnd = random.Random(seed)
        print(f'\n  seed={seed}', file=sys.stderr, end='')
        sid = new_sid('c11')
        tp = os.path.join(SCR, sid + '.jsonl')
        open(tp, 'w').close()
        register(sid, transcript=tp)
        state = {'h': 0, 'b': 0, 'f': 0, 'humans': [], 'bash': [], 'files': []}
        skipped, rounds = 0, 12
        for step in range(rounds):
            write_lines(tp, self.gen(rnd, rnd.randrange(200, 3000), state))
            inp = {'hook_event_name': rnd.choice(['Stop', 'Stop', 'SessionEnd']), 'session_id': sid, 'cwd': CWD_PROJ,
                   'transcript_path': tp}
            k = rnd.choice([2, 2, 3])
            procs = []
            for i in range(k):
                p = self.spawn(inp, inp['hook_event_name'])
                procs.append(p)
                if rnd.random() < 0.5:
                    time.sleep(rnd.random() * 0.05)
            data = json.dumps(inp).encode()
            for p in procs:
                p.stdin.write(data)
                p.stdin.close()
            for p in procs:
                so = p.stdout.read()
                p.stdout.close()
                p.wait(timeout=10)
                self.assertEqual(p.returncode, 0)
                self.assertEqual(so, b'', 'Stop · SessionEnd 는 stdout 없음')
            notes = [r[0] for r in q("""select note from mem.hook_events where session_id = %s
                                        order by id desc limit %s""", (sid, k))]
            skipped += sum('추출 건너뜀' in (x or '') for x in notes)
            self.check_no_dup(sid, state, complete=False)
        # 끝까지 읽힐 때까지 Stop 을 하나씩
        total = n_lines(tp)
        for _ in range(30):
            rc, out, el = run_hook({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': CWD_PROJ,
                                    'transcript_path': tp})
            self.assertEqual(out, '')
            if q('select last_extract_line from mem.sessions where session_id = %s', (sid,))[0][0] == total:
                break
        self.assertEqual(q('select last_extract_line from mem.sessions where session_id = %s', (sid,))[0][0], total)
        before = self.check_no_dup(sid, state, complete=True)
        print(f' · 동시 실행 중 잠금으로 건너뜀 {skipped}회 · 줄 {total} · raw {len(before)}', file=sys.stderr, end='')
        self.assertGreater(skipped, 0, '동시 실행이 한 번도 겹치지 않았다(시험이 동시성을 못 만듦)')

        # 이어서 새 줄만
        new = [tl_user('C11 새 입력 하나'), tl_tool('Bash', {'command': 'echo c11-new'}),
               tl_tool('Write', {'file_path': '/c11/new.go'}), tl_user('C11 새 입력 둘')]
        state['humans'] += ['C11 새 입력 하나', 'C11 새 입력 둘']
        state['bash'].append('echo c11-new')
        state['files'].append('/c11/new.go')
        write_lines(tp, new)
        ids0 = {r[0] for r in before}
        rc, out, el = run_hook({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp})
        self.assertEqual(out, '')
        after = self.check_no_dup(sid, state, complete=True)
        added = [r for r in after if r[0] not in ids0]
        self.assertEqual(len(added), 4, added)   # 사람 2 · Bash 묶음 1 · 파일 묶음 1
        self.assertEqual(sorted(r[1] for r in added if r[1].startswith('사람')),
                         ['사람 입력: C11 새 입력 둘', '사람 입력: C11 새 입력 하나'])
        for r in added:
            m = re.search(r':(\d+)(?:-(\d+))?$', r[3])
            self.assertGreater(int(m.group(1)), total, r)

    def test_noise_excluded(self):
        """7절 4: <command-name> · <command-message> · <local-command-stdout> 줄과 설정 MEMDB_NOISE_PREFIXES 로 시작하는 입력은 뺀다."""
        sid = new_sid('c11n')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [
            tl_user('<command-name>/clear</command-name>\n<command-message>clear</command-message>'),
            tl_user('<local-command-stdout>ok</local-command-stdout>'),
            tl_user('[자동 저장] 저장 — 다른 훅이 붙인 지시'),
            tl_user('[알림 훅 — 시험] 저장하라'),
            tl_user('<command-message>x</command-message>\nC11N 진짜 지시'),
            tl_user('C11N 보통 입력'),
        ], mode='w')
        register(sid, transcript=tp)
        rc, out, _ = run_hook({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp})
        self.assertEqual((rc, out), (0, ''))
        got = sorted(r[2] for r in self.raws(sid))
        self.assertEqual(got, ['C11N 보통 입력', 'C11N 진짜 지시'])


FOUR12 = """요약 본문 C12 — 사용자 원문: "그대로"
## 현재 상태
- {ctx}
## 결정
- C12 결정 하나 — 이유: 시험 — 정한 사람: 사용자
## 할 일
- C12 할 일 가 #10001
- C12 할 일 나
## 끝난 일
- {done}
"""


P12H, P12C = HOOK_PATH + '.c12', CLI_PATH + '.c12'


def snapshot(path):
    rows = q("""select kind, status, title from mem.items where path = %s::ltree and kind in ('context','decision','todo','done')
                order by kind, status, title""", (path,))
    return [tuple(r) for r in rows]


class C12_Wrap(unittest.TestCase):
    """12. memdb wrap 은 PostCompact 와 같은 결과, 같은 글 두 번이면 두 번째 새로 넣는 것 0(summary 포함)."""

    def wrap(self, text, path=None):
        path = path or P12C
        rc, out, err = memdb('wrap', '--path', path, stdin=text)
        self.assertEqual(rc, 0, err)
        self.assertLessEqual(len(out.strip().splitlines()), 10, out)
        return out

    def test_same_as_postcompact(self):
        sid = new_sid('c12')
        register(sid, path=P12H)
        texts = [FOUR12.format(ctx='C12 상태 1', done='C12 다른 끝난 일'),
                 FOUR12.format(ctx='C12 상태 2', done='C12 할 일 나'),
                 FOUR12.format(ctx='C12 상태 1', done='C12 할 일 나')]
        for t in texts:
            rc, _, _ = run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid,
                                 'cwd': CWD_PROJ, 'compact_summary': t})
            self.assertEqual(rc, 0)
            self.assertTrue(last_event(sid, 'PostCompact')[0])
            self.wrap(t)
            self.assertEqual(snapshot(P12H), snapshot(P12C))
        print('\n  ' + repr(snapshot(P12C))[:300], file=sys.stderr, end='')
        n_sum_h = q("select count(*) from mem.items where path = %s and kind = 'summary'", (P12H,))[0][0]
        n_sum_c = q("select count(*) from mem.items where path = %s and kind = 'summary'", (P12C,))[0][0]
        self.assertEqual((n_sum_h, n_sum_c), (3, 3))
        act = q("select title from mem.items where path = %s and kind = 'context' and status = 'active'", (P12C,))
        self.assertEqual(act, [('C12 상태 1',)])

    def test_twice_zero(self):
        t = FOUR12.format(ctx='C12b 상태', done='C12b 끝').replace('C12 ', 'C12b ')
        out1 = self.wrap(t)
        n1 = q('select count(*) from mem.items where path = %s', (P12C,))[0][0]
        out2 = self.wrap(t)
        n2 = q('select count(*) from mem.items where path = %s', (P12C,))[0][0]
        print(f'\n  1번째: {out1.strip()!r}\n  2번째: {out2.strip()!r}', file=sys.stderr, end='')
        self.assertIn('넣음: context 1 · decision 1 · todo 2 · done 1', out1)
        self.assertIn('넣음: context 0 · decision 0 · todo 0 · done 0', out2)
        self.assertIn('(이미 있음)', out2.splitlines()[0])
        self.assertEqual(n1, n2)
        self.assertRegex(out1.splitlines()[0], r'summary #\d+$')
        s = q("select title from mem.items where path = %s and kind = 'summary'", (P12C,))
        self.assertRegex(s[0][0], r'^마무리 \d{4}-\d{2}-\d{2} \d{2}:\d{2}$')


P_C13 = CLI_PATH + '.c13'


class C13_Defects(unittest.TestCase):
    """13. 6절 ①–⑤ 재현 시험."""

    def active_ctx(self, path=P_C13):
        return q("select id, title from mem.items where path = %s and kind = 'context' and status = 'active'", (path,))

    def test_1_context_xyx_cli(self):
        ids = []
        for t in ('C13 X', 'C13 Y', 'C13 X'):
            rc, out, err = memdb('add', '--kind', 'context', '--title', t, '--path', P_C13)
            self.assertEqual(rc, 0, err)
            ids.append(int(re.match(r'#(\d+)', out).group(1)))
        self.assertEqual(ids[0], ids[2])
        self.assertEqual(self.active_ctx(), [(ids[0], 'C13 X')])
        self.assertEqual(q('select status from mem.items where id = %s', (ids[1],))[0][0], 'superseded')

    def test_1_context_random_order_wrap(self):
        seed = int(os.environ.get('MEMDB_SEED') or random.randrange(1 << 30))
        rnd = random.Random(seed)
        print(f'\n  seed={seed}', file=sys.stderr, end='')
        names = ['C13r X', 'C13r Y', 'C13r Z']
        seq = [rnd.choice(names) for _ in range(20)]
        for i, n in enumerate(seq):
            t = f'요약 {i}\n## 현재 상태\n- {n}\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- 없음\n'
            rc, out, err = memdb('wrap', '--path', P_C13, stdin=t)
            self.assertEqual(rc, 0, err)
            act = self.active_ctx()
            self.assertEqual(len(act), 1, f'seed={seed} step {i} {seq[:i + 1]}: {act}')
            self.assertEqual(act[0][1], n, f'seed={seed} step {i} {seq[:i + 1]}')

    def wrap_done(self, ctx, done):
        t = f'요약 {ctx}\n## 현재 상태\n- {ctx}\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- {done}\n'
        rc, out, err = memdb('wrap', '--path', P_C13, stdin=t)
        self.assertEqual(rc, 0, err)
        return out

    def test_2_done_idempotent(self):
        o1 = self.wrap_done('C13 a', 'C13 끝난 것')
        o2 = self.wrap_done('C13 b', 'C13 끝난 것')
        self.assertIn('done 1', o1)
        self.assertIn('done 0', o2)
        self.assertRegex(o2, r'끝난 일 1')
        self.assertEqual(q("select count(*) from mem.items where path = %s and title = 'C13 끝난 것'",
                           (P_C13,))[0][0], 1)
        # open todo 를 닫은 뒤 다시 「끝난 일」 → 새 done 안 넣음
        memdb('add', '--kind', 'todo', '--title', 'C13 할 일 T', '--path', P_C13)
        o3 = self.wrap_done('C13 c', 'C13 할 일 T')
        self.assertRegex(o3, r'완료 처리한 todo 1: #\d+')
        o4 = self.wrap_done('C13 d', 'C13 할 일 T')
        self.assertIn('done 0', o4)
        self.assertEqual(q("select kind, status from mem.items where path = %s and title = 'C13 할 일 T'",
                           (P_C13,)), [('todo', 'done')])
        # 30일 넘은 done 은 막지 않는다
        q("""insert into mem.items(path, kind, status, title, happened_on, hash)
             values (%s::ltree, 'done', 'active', 'C13 오래된 끝', current_date - 40, %s)""",
          (P_C13, 'memdbtest-c13-old-' + uuid.uuid4().hex))
        o5 = self.wrap_done('C13 e', 'C13 오래된 끝')
        self.assertIn('done 1', o5)

    def test_3_inbox_limit(self):
        n = 30
        for i in range(n):
            rc, out, err = memdb('inbox', 'put', '--to', P_C13, '--body', f'C13 알림 {i:02d} ' + '가' * 140)
            self.assertEqual(rc, 0, err)
        got, rounds = [], 0
        while True:
            rc, out, err = memdb('inbox', 'take', '--path', P_C13)
            self.assertEqual(rc, 0, err)
            out = out.rstrip('\n')
            if out == '(없음)':
                break
            rounds += 1
            self.assertLessEqual(len(out), 2000, len(out))
            ids = re.findall(r'^- inbox#(\d+) ', out, re.M)
            got += ids
            left = q('select count(*) from mem.inbox where to_path = %s and delivered_at is null', (P_C13,))[0][0]
            if left:
                self.assertRegex(out.splitlines()[-1], rf'^… {left}건 더')
            else:
                self.assertNotIn('건 더', out.splitlines()[-1])
            self.assertLess(rounds, 10)
        self.assertEqual(len(got), n)
        self.assertEqual(len(set(got)), n)
        self.assertGreaterEqual(rounds, 2)
        # 혼자서 넘는 한 건 → 잘라서 꺼내고 막히지 않음
        memdb('inbox', 'put', '--to', P_C13, '--body', 'C13 큰 알림 ' + '나' * 5000)
        memdb('inbox', 'put', '--to', P_C13, '--body', 'C13 작은 알림')
        rc, out, _ = memdb('inbox', 'take', '--path', P_C13)
        self.assertLessEqual(len(out.rstrip('\n')), 2000)
        self.assertIn('C13 큰 알림', out)
        rc, out2, _ = memdb('inbox', 'take', '--path', P_C13)
        self.assertIn('C13 작은 알림', out2)

    def test_4_issue_clip(self):
        cases = [('#10001', '#10001'), ('#7', '#7'), ('가' * 100, None), ('tracker issue 10001 관련', '#10001'),
                 ('x' * 300, None)]
        for given, exp in cases:
            rc, out, err = memdb('add', '--kind', 'fact', '--title', f'C13 issue {uuid.uuid4().hex[:6]}',
                                 '--issue', given, '--path', P_C13)
            self.assertEqual(rc, 0, err)
            iid = int(re.match(r'#(\d+)', out).group(1))
            got = q('select issue from mem.items where id = %s', (iid,))[0][0]
            if exp:
                self.assertEqual(got, exp, given)
            else:
                self.assertLessEqual(len(got), 40, got)
                self.assertTrue(given.startswith(got.rstrip('…')), got)

    def test_5_backup_names_and_replace_fail(self):
        before = set(glob.glob(BACKUP_DIR + '/claude_mem-*.dump'))
        ps = [subprocess.Popen([PY, MEMDB, 'backup'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=WSD)
              for _ in range(2)]
        outs = [(p.communicate(timeout=600), p.returncode) for p in ps]
        made = sorted(set(glob.glob(BACKUP_DIR + '/claude_mem-*.dump')) - before)
        try:
            for (so, se), rc in outs:
                self.assertEqual(rc, 0, se)
            self.assertEqual(len(made), 2, (made, outs))
            for f in made:
                self.assertRegex(os.path.basename(f), r'^claude_mem-\d{8}-\d{6}-\d+\.dump$')
                p = subprocess.run(['pg_restore', '-l', f], capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
            print(f'\n  {[os.path.basename(x) for x in made]}', file=sys.stderr, end='')
        finally:
            for f in made:
                os.remove(f)
        # os.replace 실패 → 한 줄 오류 · .part 안 남음 (CLI main 을 같은 프로세스에서, os.replace 만 바꿔치기)
        import importlib.machinery
        import importlib.util
        import io
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader('memdb_cli_t', MEMDB)
        spec = importlib.util.spec_from_loader('memdb_cli_t', loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        real = os.replace

        def bad(src, dst, *a, **k):
            if str(src).endswith('.part'):
                raise OSError(28, 'No space left on device (시험)')
            return real(src, dst, *a, **k)
        before = set(glob.glob(BACKUP_DIR + '/*'))
        err = io.StringIO()
        with mock.patch('os.replace', bad), mock.patch('sys.stderr', err):
            rc = cli.main(['backup'])
        left = sorted(set(glob.glob(BACKUP_DIR + '/*')) - before)
        for f in left:
            os.remove(f)
        self.assertEqual(rc, 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
        self.assertIn('백업 파일 옮기기 실패', err.getvalue())
        self.assertEqual(left, [], '.part 가 남았다')
        print(f' · 실패 출력: {err.getvalue().strip()}', file=sys.stderr, end='')


P_C14 = CLI_PATH + '.c14'


class C14_FindRaw(unittest.TestCase):
    def test_raw_excluded(self):
        tok = 'zw' + uuid.uuid4().hex[:6]
        rc, o, e = memdb('add', '--kind', 'fact', '--title', f'{tok} 사실', '--path', P_C14)
        f_id = int(o[1:].split()[0])
        rc, o, e = memdb('add', '--kind', 'raw', '--title', f'{tok} 원문', '--path', P_C14)
        r_id = int(o[1:].split()[0])
        rc, out, err = memdb('find', tok, '--path', P_C14)
        self.assertEqual(rc, 0, err)
        ids = [int(x) for x in re.findall(r'^#(\d+) ', out, re.M)]
        self.assertEqual(ids, [f_id])
        self.assertNotIn(' raw/', out)
        self.assertEqual(out.strip().splitlines()[-1], '(raw 에 1건 더 — --raw)')
        for extra in (['--raw'], ['--kind', 'raw']):
            rc, out, err = memdb('find', tok, '--path', P_C14, *extra)
            ids = {int(x) for x in re.findall(r'^#(\d+) ', out, re.M)}
            self.assertIn(r_id, ids, extra)
            self.assertNotIn('raw 에', out)


P_C15 = CLI_PATH + '.c15'


class C15_Export(unittest.TestCase):
    def test_export(self):
        t = ('요약 C15\n## 현재 상태\n- C15 지금 상태\n## 결정\n- C15 결정 — 이유: x — 정한 사람: 사용자\n'
             '## 할 일\n- C15 열린 할 일 #10001\n- C15 닫을 할 일\n## 끝난 일\n- 없음\n')
        memdb('wrap', '--path', P_C15, stdin=t)
        memdb('wrap', '--path', P_C15, stdin=t.replace('## 끝난 일\n- 없음', '## 끝난 일\n- C15 닫을 할 일')
              .replace('요약 C15', '요약 C15 2'))
        rc, out, err = memdb('export', '--path', P_C15)
        self.assertEqual(rc, 0, err)
        heads = [ln for ln in out.splitlines() if ln.startswith('## ')]
        self.assertEqual(heads, ['## 현재 상태', '## 열린 할 일', '## 최근 결정', '## 끝난 일', '## 마무리/요약 목록'])
        self.assertTrue(out.startswith(f'# memdb 내보내기 — {P_C15}'))
        sec = lambda name: out.split(f'## {name}\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('- [ ] C15 열린 할 일 #10001', sec('열린 할 일'))
        self.assertNotIn('C15 닫을 할 일', sec('열린 할 일'))
        self.assertIn('C15 결정 — 이유: x — 정한 사람: 사용자', sec('최근 결정'))
        self.assertIn('- [x] ', sec('끝난 일'))
        self.assertIn('C15 닫을 할 일', sec('끝난 일'))
        self.assertIn('C15 지금 상태', sec('현재 상태'))
        self.assertEqual(len(re.findall(r'^### ', sec('마무리/요약 목록'), re.M)), 2)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()[:30]), file=sys.stderr, end='')


P_C17 = HOOK_PATH + '.c17'   # C6 등 HOOK_PATH 를 보는 시험과 섞이지 않게


class C17_PostCompactInject(unittest.TestCase):
    """17. 주입 대상 세션: 새 compact_boundary 뒤 첫 UserPromptSubmit → state 1회, 다음 입력엔 없음. 요약 없으면 없음."""

    def setUp(self):
        self.sw = switch_file('inject_c17', P_C17 + '\n')
        q("""insert into mem.items(path, kind, status, title, hash) values (%s::ltree, 'todo', 'open', 'C17 열린 할 일', %s)
             on conflict (hash) do nothing""", (P_C17, 'memdbtest-c17-todo'))

    def ups(self, sid, tp, sw=None):
        rc, out, el = run_hook({'hook_event_name': 'UserPromptSubmit', 'prompt': '입력', 'session_id': sid,
                                'cwd': CWD_PROJ, 'transcript_path': tp}, env={'MEMDB_INJECT_SWITCH': sw or self.sw})
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        return ctx_of(out)

    def test_boundary(self):
        sid = new_sid('c17')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('C17 처음')], mode='w')
        register(sid, path=P_C17, transcript=tp)
        self.assertIsNone(self.ups(sid, tp), '요약 없으면 주입 없음')
        self.assertIsNone(self.ups(sid, tp))
        write_lines(tp, [tl_boundary(utc_now_z()), tl_user('요약 뒤')])
        c = self.ups(sid, tp)
        self.assertIsNotNone(c, '요약 뒤 첫 입력에 주입')
        self.assertTrue(c.startswith(f'[memdb 상태 — {P_C17} · '))
        self.assertIn('C17 열린 할 일', c)
        self.assertLessEqual(len(c), 4000)
        for _ in range(3):
            self.assertIsNone(self.ups(sid, tp), '같은 요약에 두 번 넣지 않음')
        # 두 번째 요약(시각을 앞당겨 이전 주입이 오래된 것처럼)
        q("update mem.sessions set last_inject_at = now() - interval '10 minutes' where session_id = %s", (sid,))
        write_lines(tp, [tl_boundary(utc_now_z()), tl_user('두 번째 요약 뒤')])
        self.assertIsNotNone(self.ups(sid, tp))
        self.assertIsNone(self.ups(sid, tp))

    def test_postcompact_only(self):
        """transcript 에 boundary 가 없어도 PostCompact(last_compact_at) 로 주입."""
        sid = new_sid('c17p')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('C17p')], mode='w')
        register(sid, path=P_C17, transcript=tp)
        self.assertIsNone(self.ups(sid, tp))
        run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid, 'cwd': CWD_PROJ,
                  'compact_summary': '요약\n## 현재 상태\n- C17p 상태\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- 없음\n'})
        c = self.ups(sid, tp)
        self.assertIsNotNone(c)
        self.assertIn('C17p 상태', c)
        self.assertIsNone(self.ups(sid, tp))

    def test_compact_injects_fresh_once(self):
        """12-16 실측 순서(SessionStart(compact) → PostCompact): SessionStart 는 주입하지 않고, PostCompact 가 갱신한
        상태를 다음 첫 입력에 한 번만 넣는다(두 번째 입력엔 없음)."""
        for order in (('SessionStart', 'PostCompact'), ('PostCompact', 'SessionStart')):
            sid = new_sid('c17f')
            tp = os.path.join(SCR, sid + '.jsonl')
            write_lines(tp, [tl_user('C17f')], mode='w')
            register(sid, path=P_C17, transcript=tp)
            write_lines(tp, [tl_boundary(utc_now_z(-0.5))])
            for ev in order:
                if ev == 'SessionStart':
                    rc, out, _ = run_hook({'hook_event_name': 'SessionStart', 'source': 'compact', 'session_id': sid,
                                           'cwd': CWD_PROJ, 'transcript_path': tp}, env={'MEMDB_INJECT_SWITCH': self.sw})
                    self.assertEqual(out, '', order)
                else:
                    run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid, 'cwd': CWD_PROJ,
                              'compact_summary': f'요약\n## 현재 상태\n- C17f 새 상태 {order[0]}\n## 결정\n- 없음\n'
                                                 '## 할 일\n- 없음\n## 끝난 일\n- 없음\n'})
            c = self.ups(sid, tp)
            self.assertIsNotNone(c, order)
            self.assertIn(f'C17f 새 상태 {order[0]}', c, '갱신된 상태')
            self.assertIsNone(self.ups(sid, tp), '같은 요약에 두 번 넣지 않음')

    def test_not_target(self):
        sid = new_sid('c17n')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('C17n'), tl_boundary(utc_now_z())], mode='w')
        register(sid, path=P_C17, transcript=tp)
        self.assertIsNone(self.ups(sid, tp, sw=switch_file('inject_other', 'ws.proj\n')))
        self.assertIsNone(self.ups(sid, tp, sw=os.path.join(SCR, 'none')))


# ================================================================ 검토 결함 재현 (12-16 2차: R1–R4)

PROJ_SUB_PATH = 'ws.proj.client'


def proj_ctx_ids():
    return [r[0] for r in q("select id from mem.items where path = 'ws.proj' and kind = 'context' and status = 'active'")]


class R1_ModuleOpenedFolder(unittest.TestCase):
    """결함 1: claude-sessions 없는 하위 폴더(proj/client)에서 연 세션이 조상 path(ws.proj)로 정해져
    proj루트 상태를 주입받고 PostCompact 가 ws.proj 에 쓴다 — 연 폴더 그대로(ws.proj.client)여야 한다."""

    @classmethod
    def setUpClass(cls):
        assert os.path.isdir(PROJ_SUB) and not os.path.isdir(PROJ_SUB + '/claude-sessions')
        q("""insert into mem.items(path, kind, status, title, hash) values ('ws.proj', 'todo', 'open', 'R1 proj루트 할 일',
             'memdbtest-r1-proj-todo') on conflict (hash) do nothing""")

    def tearDown(self):
        q("delete from mem.items where path <@ %s::ltree and session_id like 'memdbtest-%%'", (PROJ_SUB_PATH,))

    def ss(self, sid, src, sw=None, pd=PROJ_SUB, cwd=PROJ_SUB, tp=None, roots=None):
        env = {}
        if sw:
            env['MEMDB_INJECT_SWITCH'] = sw
        if roots:
            env['MEMDB_ROOTS_FILE'] = roots
        if pd:
            env['CLAUDE_PROJECT_DIR'] = pd
        inp = {'hook_event_name': 'SessionStart', 'source': src, 'session_id': sid, 'cwd': cwd}
        if tp:
            inp['transcript_path'] = tp
        rc, out, el = run_hook(inp, env=env)
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        return out

    def test_a_pd_sub_no_inject(self):
        """PD=proj/client: path 는 ws.proj.client. ① 범위가 proj 폴더(정확히)뿐이면 범위 밖 — 기록 · 주입 없음
        ② proj 아래 전부(/**)여도 주입은 자기 path(ws.proj.client) 상태뿐 — proj루트 상태는 받지 않는다."""
        sw = switch_file('r1_proj', 'ws.proj\n')
        for src in ('startup', 'compact', 'clear', 'resume'):
            sid = new_sid('r1a')
            out = self.ss(sid, src, sw)
            self.assertEqual(q('select 1 from mem.sessions where session_id = %s', (sid,)), [], src)
            self.assertEqual(out, '', f'{src}: 모듈 세션에 주입됨')
            self.assertIn(f'범위 밖 {PROJ_SUB_PATH}', last_event(sid, 'SessionStart')[1])
        allp = switch_file('r1_roots_all', f'{WSD}/proj/**\n')
        for src in ('startup', 'clear', 'resume'):
            sid = new_sid('r1a')
            out = self.ss(sid, src, roots=allp)
            row = q('select path::text, last_inject_at from mem.sessions where session_id = %s', (sid,))[0]
            self.assertEqual(row[0], PROJ_SUB_PATH, src)
            self.assertNotIn('[memdb 상태 — ws.proj · ', out, f'{src}: 조상 상태가 주입됨')
            self.assertNotIn('R1 proj루트 할 일', out)
        sid = new_sid('r1a')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('r1'), tl_boundary(utc_now_z())], mode='w')
        rc, out, el = run_hook({'hook_event_name': 'UserPromptSubmit', 'prompt': 'x', 'session_id': sid,
                                'cwd': PROJ_SUB, 'transcript_path': tp},
                               env={'MEMDB_ROOTS_FILE': allp, 'CLAUDE_PROJECT_DIR': PROJ_SUB})
        self.assertNotIn('R1 proj루트 할 일', out, 'UPS(요약 뒤)에 모듈 세션이 proj루트 상태를 받음')

    def test_b_pd_sub_postcompact_not_into_proj(self):
        """PD=proj/client 세션의 PostCompact 는 ws.proj 의 active context 를 건드리지 않는다."""
        before = proj_ctx_ids()
        sid = new_sid('r1b')
        rc, out, el = run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid,
                                'cwd': PROJ_SUB, 'compact_summary': FOUR.format(
                                    ctx='R1 모듈 상태', dec='R1 결정', todo1='R1 할 일', todo2='R1 할 일2', done='R1 끝')},
                               env={'CLAUDE_PROJECT_DIR': PROJ_SUB})
        self.assertEqual(rc, 0)
        self.assertEqual(proj_ctx_ids(), before, 'ws.proj active context 가 바뀜')
        rows = q("select path::text, kind from mem.items where session_id = %s", (sid,))
        self.assertTrue(rows)
        self.assertEqual({r[0] for r in rows}, {PROJ_SUB_PATH}, rows)

    def test_d_legacy_row_no_inject(self):
        """이미 조상 path 로 적힌 세션(옛 판) — PD 가 다르면 주입하지 않는다(시험 path 로 대신)."""
        sw = switch_file('r1_legacy', HOOK_PATH + '\n')
        sid = new_sid('r1d')
        register(sid, path=HOOK_PATH)
        out = self.ss(sid, 'startup', sw)
        self.assertEqual(out, '', 'PD(ws.proj.client) ≠ 세션 path 인데 주입됨')

    def test_e_no_pd_cwd_fallback(self):
        """PD 가 없으면(cwd 대체) 가장 가까운 claude-sessions 조상 path(ws.proj)로 정해지고 주입된다 — 남은 경로 확인용."""
        sw = switch_file('r1_nopd', 'ws.proj\n')
        sid = new_sid('r1e')
        out = self.ss(sid, 'startup', sw, pd=None)
        row = q('select path::text from mem.sessions where session_id = %s', (sid,))[0]
        print(f'\n  PD 없음 · cwd={PROJ_SUB}: path={row[0]} · 주입={"있음 " + str(len(ctx_of(out))) + "자" if out else "없음"}',
              file=sys.stderr, end='')
        self.assertEqual(row[0], 'ws.proj')
        self.assertNotEqual(out, '', '(남은 경로) PD 없음이면 proj루트 상태 주입')


class R2_WrapPath(unittest.TestCase):
    """결함 2: state 꼬리가 memdb wrap 을 --path 없이 안내한다."""

    def test_a_state_footer_has_path(self):
        p = CLI_PATH + '.r2'
        q("""insert into mem.items(path, kind, status, title, body, hash) values
             (%s::ltree, 'context', 'active', 'R2 상태', %s, %s)""", (p, '본문 ' * 3000, 'memdbtest-r2-ctx'))
        for i in range(20):
            q("""insert into mem.items(path, kind, status, title, hash) values (%s::ltree, 'todo', 'open', %s, %s)""",
              (p, f'R2 할 일 {i} ' + '길게 ' * 30, f'memdbtest-r2-todo-{i}'))
        for mx in ('300', '1000', '2500', '4000'):
            rc, out, err = memdb('state', '--path', p, '--max', mx)
            self.assertEqual(rc, 0, err)
            out = out.rstrip('\n')
            self.assertLessEqual(len(out), int(mx))
            self.assertEqual(out.splitlines()[-1], f'{mc.STATE_FOOTER} --path {p}', mx)

    def test_c_wrap_follows_cwd_without_path(self):
        """(설계 확인) wrap 은 --path 없으면 cwd 로 정한다 — 그래서 안내문에 --path 가 필요하다."""
        d = tempfile.mkdtemp(prefix='r2wrap-', dir=SCR)       # 워크스페이스 밖 → ext.… 고유 path
        exp = mc.dir_to_ltree(d)
        try:
            p = subprocess.run([PY, MEMDB, 'wrap', '--title', 'r2'], input='## 현재 상태\n- R2 cwd 상태\n'.encode(),
                               capture_output=True, env=dict(os.environ), cwd=d, timeout=60)
            out = p.stdout.decode()
            self.assertEqual(p.returncode, 0, p.stderr.decode())
            self.assertTrue(out.startswith(exp + ' '), (exp, out))
            p2 = subprocess.run([PY, MEMDB, 'wrap', '--title', 'r2b', '--path', CLI_PATH + '.r2'],
                                input='## 현재 상태\n- R2 path 상태\n'.encode(), capture_output=True, cwd=d, timeout=60)
            self.assertTrue(p2.stdout.decode().startswith(CLI_PATH + '.r2 '), p2.stdout.decode())
        finally:
            q('delete from mem.items where path <@ %s::ltree', (exp,))


R3_WRAPPER = r'''
import importlib.util, sys, time
sys.path.insert(0, LIB)
import memdb_core
mode = sys.argv[1]
if mode == 'inbox_raise':
    def f(*a, **k):
        raise RuntimeError('시험 inbox 실패')
    memdb_core.inbox_take = f
elif mode == 'inbox_slow':
    def f(*a, **k):
        time.sleep(3)
        return ''
    memdb_core.inbox_take = f
elif mode == 'state_slow':
    _orig = memdb_core.state_text
    def f(*a, **k):
        time.sleep(3)
        return _orig(*a, **k)
    memdb_core.state_text = f
spec = importlib.util.spec_from_file_location('memdb_hook_t', HOOK)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.main()
'''


class R3_InjectOrder(unittest.TestCase):
    """결함 3: 요약 뒤 보완 주입에서 last_inject_at 을 먼저 적고 inbox · 출력이 실패하면 그 요약 주입이 사라진다.
    무작위 순서(요약 · 고장 종류)로 「요약마다 state 는 정확히 한 번 이상, 낸 뒤에는 다시 안 냄」을 본다."""

    P = HOOK_PATH + '.r3'

    def setUp(self):
        self.sw = switch_file('inject_r3', self.P + '\n')
        q("""insert into mem.items(path, kind, status, title, hash) values (%s::ltree, 'todo', 'open', 'R3 열린 할 일', %s)
             on conflict (hash) do nothing""", (self.P, 'memdbtest-r3-todo'))
        self.wr = os.path.join(SCR, 'r3_wrapper.py')
        with open(self.wr, 'w') as f:
            f.write(f'HOOK = {HOOK!r}\nLIB = {LIB!r}\n' + R3_WRAPPER)

    def ups(self, sid, tp, mode):
        e = hook_env({'MEMDB_INJECT_SWITCH': self.sw})
        inp = {'hook_event_name': 'UserPromptSubmit', 'prompt': '입력', 'session_id': sid, 'cwd': CWD_PROJ,
               'transcript_path': tp}
        t0 = time.monotonic()
        p = subprocess.run([PY, self.wr, mode], input=json.dumps(inp).encode(), capture_output=True, env=e,
                           cwd=CWD_PROJ, timeout=15)
        el = time.monotonic() - t0
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-500:])
        self.assertLess(el, 2.5, mode)
        c = ctx_of(p.stdout.decode('utf-8', 'replace'))
        return c is not None and c.startswith(f'[memdb 상태 — {self.P} · ')

    def test_fixed_modes(self):
        for mode in ('inbox_raise', 'inbox_slow', 'state_slow'):
            sid = new_sid('r3f')
            tp = os.path.join(SCR, sid + '.jsonl')
            write_lines(tp, [tl_user('R3'), tl_boundary(utc_now_z())], mode='w')
            register(sid, path=self.P, transcript=tp)
            got = self.ups(sid, tp, mode)
            li = q('select last_inject_at from mem.sessions where session_id = %s', (sid,))[0][0]
            if mode == 'inbox_raise':
                self.assertTrue(got, 'inbox 오류여도 state 는 나가야 함')
                self.assertIsNotNone(li)
                self.assertFalse(self.ups(sid, tp, 'none'), '낸 뒤 다시 냄')
            else:
                self.assertFalse(got)
                self.assertIsNone(li, f'{mode}: 내지 못했는데 last_inject_at 이 적힘 → 주입 유실')
                self.assertTrue(self.ups(sid, tp, 'none'), f'{mode}: 다음 입력에서 다시 넣지 않음')
                self.assertFalse(self.ups(sid, tp, 'none'))

    def test_random_order(self):
        seed = int(os.environ.get('R3_SEED') or random.randrange(1 << 30))
        rnd = random.Random(seed)
        print(f'\n  seed={seed}', file=sys.stderr, end='')
        sid = new_sid('r3r')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('R3 시작')], mode='w')
        register(sid, path=self.P, transcript=tp)
        pending, log = False, []
        for step in range(22):
            if rnd.random() < 0.4:
                time.sleep(0.05)
                write_lines(tp, [tl_boundary(utc_now_z()), tl_user(f'요약 뒤 {step}')])
                pending = True
                log.append('B')
            mode = rnd.choices(['none', 'inbox_raise', 'inbox_slow', 'state_slow'], [5, 3, 1, 1])[0]
            if mode in ('inbox_slow', 'state_slow') and not pending:
                mode = 'none'     # 시간 절약: 낼 것이 없을 때 느린 고장은 의미 없음
            got = self.ups(sid, tp, mode)
            log.append(f'{mode}:{int(got)}')
            if got:
                self.assertTrue(pending, f'요약 없이 주입(중복) · {log}')
                pending = False
            elif pending and mode in ('none', 'inbox_raise'):
                self.fail(f'요약 뒤 정상(또는 inbox 오류) 입력인데 주입 없음 · {log}')
        if pending:
            self.assertTrue(self.ups(sid, tp, 'none'), f'마지막 요약 유실 · {log}')
        print(f' · {" ".join(log)}', file=sys.stderr, end='')


class R4_MetaGuard(unittest.TestCase):
    """결함 4: setUpModule 없이 tearDownModule 을 부르면(모듈을 import 만 한 때) DB 를 건드리지 않는다 — 막는 장치 확인."""

    def test_import_then_teardown(self):
        before = dict((k, v) for k, v in q('select key, value from mem.meta'))
        code = ('import os, sys; sys.path.insert(0, %r); import test_memdb as t; '
                't.LOG0 = os.path.getsize(t.ERR_LOG) if os.path.exists(t.ERR_LOG) else 0; '   # 실 오류 로그는 건드리지 않게
                'print("SETUP_DONE", t.SETUP_DONE); t.tearDownModule()') % os.path.dirname(os.path.abspath(__file__))
        p = subprocess.run([PY, '-c', code], capture_output=True, timeout=60)
        after = dict((k, v) for k, v in q('select key, value from mem.meta'))
        if set(before) - set(after):     # 장치가 안 들면 그대로 되돌린다
            with db() as c, c.cursor() as cur:
                for k in set(before) - set(after):
                    cur.execute('insert into mem.meta(key, value, updated_at) values (%s, %s, now()) '
                                'on conflict do nothing', (k, before[k]))
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-500:])
        self.assertIn('SETUP_DONE False', p.stdout.decode())
        self.assertEqual(set(after), set(before), 'meta 키가 지워짐')
        self.assertEqual(after.get('last_backup'), before.get('last_backup'))
        self.assertTrue(kt.db_exists(TESTDB), '이 시험의 DB 가 지워짐')


# ================================================================ 8절 토픽(트랙) 18–22

def ids_of(out):
    return [int(x) for x in re.findall(r'^#(\d+)', out, re.M)]


def topics_of(iid):
    return q('select topics from mem.items where id = %s', (iid,))[0][0]


SEED_WS_PROJ = {'access-rule', 'arch', 'audit', 'docs', 'feature', 'net-access', 'net-conn', 'infra-sizing', 'mcp',
              'meeting', 'openvpn', 'ops', 'setup'}
SEED_WS = {'docs', 'guide', 'network', 'plugin', 'security', 'session', 'tools'}


class C18_TopicDict(unittest.TestCase):
    """18. 사전 씨앗 멱등, 별칭(「아키텍처」 · 「ARCH」)으로 add · find → 정식 이름 arch. 모르는 이름은 오류 + 가까운 이름."""

    P = HOOK_PATH + '.c18'

    def add(self, title, topic=None, path=None, ok=True):
        args = ['add', '--kind', 'fact', '--title', title, '--path', path or self.P]
        if topic is not None:
            args += ['--topic', topic]
        rc, out, err = memdb(*args)
        if not ok:
            return rc, out, err
        self.assertEqual(rc, 0, err)
        return ids_of(out)[0]

    def test_a_seed_idempotent(self):
        rc, o1, e1 = memdb('topic', 'seed')
        self.assertEqual(rc, 0, e1)
        snap = lambda: q("select path::text, name, aliases, description from mem.topics where path in ('ws', 'ws.proj') "
                         "order by 1, 2")
        s1 = snap()
        rc, o2, e2 = memdb('topic', 'seed')
        self.assertEqual(rc, 0, e2)
        self.assertIn('새로 0 · 고침 0', o2)
        self.assertEqual(snap(), s1)
        names = lambda p: {r[1] for r in s1 if r[0] == p}
        self.assertTrue(SEED_WS_PROJ <= names('ws.proj'), names('ws.proj'))
        self.assertTrue(SEED_WS <= names('ws'), names('ws'))
        arch = [r for r in s1 if r[:2] == ('ws.proj', 'arch')][0]
        self.assertTrue({'아키텍처', '설계', 'architecture'} <= set(arch[2]))
        self.assertEqual(arch[3], 'arch — 구조 결정 기록', 'description 은 HISTORY_arch.md 첫 제목 줄')
        print(f'\n  seed 1: {o1.strip()} · seed 2: {o2.strip()}', file=sys.stderr, end='')

    def test_b_alias_add_find(self):
        memdb('topic', 'seed')
        tok = 'kt18' + uuid.uuid4().hex[:6]
        a = self.add(f'{tok} 가', '아키텍처')
        b = self.add(f'{tok} 나', 'ARCH')
        c = self.add(f'{tok} 다', ' [Architecture] ')
        d = self.add(f'{tok} 라')
        for i in (a, b, c):
            self.assertEqual(topics_of(i), ['arch'])
        self.assertEqual(topics_of(d), [])
        for t in ('arch', '아키텍처', 'ARCH', '설계'):
            rc, out, err = memdb('find', tok, '--path', self.P, '--topic', t, '-n', '10')
            self.assertEqual(rc, 0, err)
            self.assertEqual(set(ids_of(out)), {a, b, c}, (t, out))
            for ln in out.splitlines():
                if ln.startswith('#'):
                    self.assertTrue(ln.endswith(' {arch}'), ln)
                    self.assertLessEqual(len(ln), 160)
        # 모르는 이름 → 오류 + 가까운 이름 제안 (add · find 둘 다, 넣지 않음)
        n0 = q('select count(*) from mem.items where path = %s', (self.P,))[0][0]
        rc, out, err = self.add(f'{tok} 마', 'archx', ok=False)
        self.assertEqual(rc, 1)
        self.assertIn('모르는 토픽: archx (가까운 것: arch', err)
        self.assertIn('memdb topic add 로 추가', err)
        rc, out, err = memdb('find', tok, '--path', self.P, '--topic', '아키텍쳐')
        self.assertEqual(rc, 1)
        self.assertIn('가까운 것: arch', err)
        # batch: "topics": [...]  · 한 줄이라도 모르면 하나도 안 넣음
        rc, out, err = memdb('add', '--batch', '-', '--path', self.P, stdin='\n'.join([
            j({'kind': 'fact', 'title': f'{tok} b1', 'topics': ['ovpn', '설정']}),
            j({'kind': 'todo', 'title': f'{tok} b2', 'topics': 'net 접속'})]))
        self.assertEqual(rc, 0, err)
        b1, b2 = ids_of(out.splitlines()[0].replace(' ', '\n'))   # 0.7.0: 둘째 줄부터는 대체 후보
        self.assertEqual(topics_of(b1), ['openvpn', 'setup'])
        self.assertEqual(topics_of(b2), ['net-conn'])
        rc, out, err = memdb('add', '--batch', '-', '--path', self.P, stdin='\n'.join([
            j({'kind': 'fact', 'title': f'{tok} b3', 'topics': ['ops']}),
            j({'kind': 'fact', 'title': f'{tok} b4', 'topics': ['없는토픽']})]))
        self.assertEqual(rc, 1)
        self.assertIn('2번째 줄 모르는 토픽: 없는토픽', err)
        self.assertEqual(q('select count(*) from mem.items where path = %s', (self.P,))[0][0], n0 + 2)
        print(f'\n  모르는 이름: {err.strip()}', file=sys.stderr, end='')

    def test_c_topic_add_alias(self):
        memdb('topic', 'seed')
        rc, out, err = memdb('topic', 'add', 'c18new', '--alias', '새토픽,Nt18', '--desc', '시험 토픽', '--path', self.P)
        self.assertEqual(rc, 0, err)
        self.assertIn('추가', out)
        i = self.add('C18 새 토픽 항목', 'NT18')
        self.assertEqual(topics_of(i), ['c18new'])
        rc, out, err = memdb('topic', 'alias', 'c18new', '둘째', '--path', self.P)
        self.assertEqual(rc, 0, err)
        self.assertEqual(topics_of(self.add('C18 둘째 별칭', '둘째')), ['c18new'])
        # 조상 사전의 이름 · 별칭은 별칭으로 못 쓴다(가리게 되므로)
        for bad in ('arch', '아키텍처'):
            rc, out, err = memdb('topic', 'alias', 'c18new', bad, '--path', self.P)
            self.assertEqual(rc, 1, (bad, out))
            self.assertIn('이미 토픽 arch(ws.proj)', err)
        rc, out, err = memdb('topics', '--path', self.P)
        self.assertEqual(rc, 0, err)
        lines = out.splitlines()
        self.assertTrue(any(ln.startswith('c18new  열림 0 · 마지막 ') and '시험 토픽' in ln for ln in lines), out)
        self.assertTrue(any(ln.startswith('arch  ') and ' · ws.proj' in ln for ln in lines), out)
        for ln in lines:
            self.assertLessEqual(len(ln), 160)

    def test_d_no_dictionary(self):
        """[검토 결함] 그 path · 조상에 사전이 없을 때(씨앗 전 · ext.*) 모르는 토픽 → ValueError 가 아니라 정해진 오류 ·
        wrap · apply_blocks(PostCompact 공용)는 트랙 없이 다 넣음."""
        P = EXT_PATH + '.c18'
        self.assertEqual(mc.topic_suggest([], 'x'), [])
        self.assertEqual(q('select count(*) from mem.topics where path @> %s::ltree', (P,))[0][0], 0, '전제: 사전 없음')
        rc, out, err = self.add('C18 사전 없음', 'x18', path=P, ok=False)
        self.assertEqual(rc, 1, (out, err))
        self.assertIn('모르는 토픽: x18 (가까운 것: 없음 — memdb topic add 로 추가)', err)
        self.assertNotIn('Traceback', err)
        rc, out, err = memdb('find', 'C18', '--path', P, '--topic', 'x18')
        self.assertEqual(rc, 1)
        self.assertNotIn('Traceback', err)
        text = '## 현재 상태\n- [긴급] C18 상태\n## 결정\n- C18 결정\n## 할 일\n- [x18] C18 할 일\n## 끝난 일\n- C18 끝\n'
        rc, out, err = memdb('wrap', '--path', P, stdin=text)
        self.assertEqual(rc, 0, err)
        self.assertIn('모르는 토픽 긴급 → 트랙 없이 넣음(가까운 것: 없음)', out)
        got = q("select kind, title, topics from mem.items where path = %s::ltree and kind <> 'summary' order by kind",
                (P,))
        self.assertEqual(got, [('context', '[긴급] C18 상태', []), ('decision', 'C18 결정', []),
                               ('done', 'C18 끝', []), ('todo', '[x18] C18 할 일', [])])
        # PostCompact 가 부르는 apply_blocks 를 직접: 예외 없이 네 블록이 다 들어감
        P2 = P + '.pc'
        conn = mc.connect()
        try:
            r = mc.apply_blocks(conn, P2, '요약\n' + text, session_id=None, source='test')
        finally:
            conn.close()
        self.assertEqual((r['context'], r['decision'], r['todo'], r['done_new']), (1, 1, 1, 1), r)
        self.assertEqual(sorted(r['unknown_topics']), [('x18', []), ('긴급', [])])


FOUR19 ="""요약 C19
## 현재 상태
- [openvpn] C19 지금 상태
## 결정
- [arch] C19 결정 가 — 이유: 시험 — 정한 사람: 사용자
- C19 결정 나
## 할 일
- [ovpn,운영] C19 할 일 가 #12345
- [모르는거] C19 할 일 나
- C19 할 일 다
- [#10001] C19 할 일 라
## 끝난 일
- [arch] C19 끝난 일
"""

EXP19 = {
    ('context', 'C19 지금 상태'): {'openvpn'},
    ('decision', 'C19 결정 가 — 이유: 시험 — 정한 사람: 사용자'): {'arch'},
    ('decision', 'C19 결정 나'): {'meeting'},
    ('todo', 'C19 할 일 가 #12345'): {'openvpn', 'ops'},
    ('todo', '[모르는거] C19 할 일 나'): set(),
    ('todo', 'C19 할 일 다'): {'meeting'},
    ('todo', '[#10001] C19 할 일 라'): {'meeting'},
    ('done', 'C19 끝난 일'): {'arch'},
}


def tsnap(path):
    rows = q("""select kind, status, title, topics from mem.items where path = %s::ltree
                and kind in ('context','decision','todo','done','summary') order by kind, title""", (path,))
    return [(k, s, t if k != 'summary' else '-', tuple(sorted(ts))) for k, s, t, ts in rows]


class C19_WrapTopics(unittest.TestCase):
    """19. wrap: [a] 줄은 a, 없는 줄은 --topic 기본, 모르는 이름은 트랙 없음 + 경고. PostCompact 도 같음. 두 번은 멱등."""

    PC, PH = CLI_PATH + '.c19', HOOK_PATH + '.c19'

    def setUp(self):
        memdb('topic', 'seed')

    def check(self, path):
        got = {(k, t): set(ts) for k, s, t, ts in tsnap(path) if k != 'summary'}
        self.assertEqual(got, EXP19)
        s = q("select topics from mem.items where path = %s and kind = 'summary'", (path,))
        self.assertEqual(len(s), 1)
        self.assertEqual(set(s[0][0]), {'openvpn', 'arch', 'meeting', 'ops'})

    def test_a_wrap_and_postcompact(self):
        # wrap 은 ws 사전만 보는 CLI_PATH 아래가 아니라 ws.proj 사전이 필요 → PC 도 ws.proj 아래로
        pc = HOOK_PATH + '.c19w'
        rc, out1, err = memdb('wrap', '--path', pc, '--topic', '회의', stdin=FOUR19)
        self.assertEqual(rc, 0, err)
        self.assertLessEqual(len(out1.strip().splitlines()), 10, out1)
        self.assertIn('넣음: context 1 · decision 2 · todo 4 · done 1', out1)
        self.assertIn('트랙 없음 1건 · 기본 토픽 meeting', out1)
        self.assertRegex(out1, r'모르는 토픽 모르는거 → 트랙 없이 넣음\(가까운 것: [^)]+\)')
        self.check(pc)
        snap1 = tsnap(pc)
        rc, out2, err = memdb('wrap', '--path', pc, '--topic', 'meeting', stdin=FOUR19)
        self.assertEqual(rc, 0, err)
        self.assertIn('넣음: context 0 · decision 0 · todo 0 · done 0', out2)
        self.assertIn('트랙 없음 0건', out2)
        self.assertEqual(tsnap(pc), snap1, '같은 글 두 번 — 멱등')
        print(f'\n  wrap 1: {out1.strip()!r}', file=sys.stderr, end='')
        # PostCompact: 세션 current_topic(meeting) 이 기본 토픽
        sid = new_sid('c19')
        register(sid, path=self.PH)
        q('update mem.sessions set current_topic = %s where session_id = %s', ('meeting', sid))
        for n in range(2):
            rc, _, el = run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid,
                                  'cwd': CWD_PROJ, 'compact_summary': FOUR19})
            self.assertEqual(rc, 0)
            self.assertLess(el, 2.0)
            ev = last_event(sid, 'PostCompact')
            self.assertTrue(ev[0], ev)
            if n == 0:
                self.assertIn('모르는 토픽 모르는거', ev[1])
                self.assertIn('기본 토픽 meeting', ev[1])
                self.check(self.PH)
                h1 = tsnap(self.PH)
        self.assertEqual(tsnap(self.PH), h1)
        self.assertEqual(tsnap(self.PH), tsnap(pc), 'PostCompact 와 wrap 결과가 같아야 함')

    def test_b_no_default_and_current_topic(self):
        """--topic 없음 → 태그 없는 줄은 트랙 없음. --topic 을 주면 세션 current_topic 갱신. 모르는 --topic 은 오류."""
        rc, out, err = memdb('wrap', '--path', self.PC, stdin='## 현재 상태\n- [network] C19b 상태\n## 결정\n- C19b 결정\n'
                                                            '## 할 일\n- 없음\n## 끝난 일\n- 없음\n')
        self.assertEqual(rc, 0, err)
        self.assertIn('트랙 없음 1건', out)
        self.assertEqual(q("select topics from mem.items where path = %s and kind = 'decision'", (self.PC,)), [([],)])
        self.assertEqual(q("select topics from mem.items where path = %s and kind = 'context'", (self.PC,)),
                         [(['network'],)])
        sid = new_sid('c19b')
        register(sid, path=self.PC)
        rc, out, err = memdb('wrap', '--path', self.PC, '--topic', 'MSS', stdin='## 할 일\n- C19b 할 일\n',
                             env={'MEMDB_SESSION': sid, 'CLAUDE_SESSION_ID': sid})
        self.assertEqual(rc, 0, err)
        self.assertIn('기본 토픽 network · 세션 기본 토픽으로 적음', out)
        self.assertEqual(q('select current_topic from mem.sessions where session_id = %s', (sid,))[0][0], 'network')
        rc, out, err = memdb('wrap', '--path', self.PC, '--topic', 'netwrk', stdin='## 할 일\n- C19b 둘\n')
        self.assertEqual(rc, 1)
        self.assertIn('모르는 토픽: netwrk (가까운 것: network', err)
        self.assertFalse(q("select 1 from mem.items where path = %s and title = 'C19b 둘'", (self.PC,)))

    def test_c_precompact_track_line(self):
        sid = new_sid('c19p')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('C19 PreCompact')], mode='w')
        register(sid, path=self.PH, transcript=tp)
        rc, out, el = run_hook({'hook_event_name': 'PreCompact', 'trigger': 'auto', 'session_id': sid, 'cwd': CWD_PROJ,
                                'transcript_path': tp})
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        lines = out.splitlines()
        self.assertIn('사용자의 원문 지시와 정정은 요약 본문에 그대로 인용한다.', lines)
        hint = [ln for ln in lines if ln.startswith('항목 앞에 [트랙] — 이 경로의 트랙: ')]
        self.assertEqual(len(hint), 1, out)
        self.assertLessEqual(len(hint[0]), 300)
        names = hint[0].split(': ', 1)[1].split(' · ')
        self.assertTrue(SEED_WS_PROJ <= set(names), names)
        self.assertGreater(lines.index(hint[0]), lines.index('사용자의 원문 지시와 정정은 요약 본문에 그대로 인용한다.'))
        self.assertLessEqual(len(out), 10000)
        self.assertTrue(last_event(sid, 'PreCompact')[0])
        print(f'\n  {hint[0]}', file=sys.stderr, end='')


class C20_StateTracks(unittest.TestCase):
    """20. state: 트랙별 묶음, 30일 비활동 트랙은 「그 밖」 한 줄, ≤4000자, 꼬리 유지."""

    P = HOOK_PATH + '.c20'

    def ins(self, title, topics, days_ago=0, kind='todo', status='open', source=None, happened_ago=None):
        happened_ago = days_ago if happened_ago is None else happened_ago
        return q("""insert into mem.items(path, kind, status, title, topics, source, happened_on, created_at, updated_at, hash)
                    values (%s::ltree, %s, %s, %s, %s::text[], %s, current_date - %s,
                            now() - make_interval(days => %s), now() - make_interval(days => %s), %s) returning id""",
                 (self.P, kind, status, title, topics, source, happened_ago, days_ago, days_ago,
                  'memdbtest-c20-' + uuid.uuid4().hex))[0][0]

    def test_tracks(self):
        arch = [self.ins(f'C20 arch 할 일 {i}', ['arch'], happened_ago=i) for i in range(6)]
        multi = self.ins('C20 arch+ops 할 일', ['arch', 'ops'])
        ops_old = [self.ins(f'C20 ops 오래된 할 일 {i}', ['ops'], 40) for i in range(2)]
        self.ins('C20 ops 최근 끝난 일', ['ops'], 1, kind='done', status='active')   # ops 활동 → 묶음
        ovpn = [self.ins(f'C20 openvpn 할 일 {i}', ['openvpn'], 40) for i in range(3)]
        imp = self.ins('C20 setup 가져온 할 일', ['setup'], 0, source='/x/claude-sessions/HISTORY_setup.md:3',
                       happened_ago=60)                                                 # 가져온 날이 아니라 그 일의 날
        none = [self.ins(f'C20 트랙 없는 할 일 {i}', [], happened_ago=i) for i in range(5)]
        rc, out, err = memdb('state', '--path', self.P)
        self.assertEqual(rc, 0, err)
        out = out.rstrip('\n')
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        self.assertLessEqual(len(out), 4000)
        self.assertEqual(out.splitlines()[-1], mc.state_footer(self.P))
        sec = out.split('## 열린 할 일', 1)[1]
        self.assertRegex(out, r'## 열린 할 일 \(18 · 표시 \d+ — ')
        heads = re.findall(r'^### (.+)$', sec, re.M)
        # 11절 2: 최근 7일 안에 생긴 할 일(arch 6 · multi · 트랙 없음 5 = 12건)은 「### 최근」 묶음(≤5)이 맨 위에.
        # 트랙 없음 묶음도 다른 트랙처럼 활동 순서에 끼므로 맨 끝이라는 보장은 없다(예전 기대 heads[-1] 을 고침)
        self.assertEqual(heads[0], '최근 (7일 안 열림 12)', heads)
        self.assertIn('(트랙 없음) (열림 5)', heads)
        self.assertIn('arch (열림 7)', heads)
        self.assertIn('ops (열림 3)', heads)
        self.assertFalse(any(h.startswith(('openvpn', 'setup')) for h in heads), heads)
        other = [ln for ln in sec.splitlines() if ln.startswith('그 밖: ')]
        self.assertEqual(other, ['그 밖: openvpn 3 · setup 1'])

        def group(name):
            return sec.split(f'### {name}', 1)[1].split('\n###', 1)[0].split('\n그 밖', 1)[0]
        rec = ids_of(re.sub(r'^- ', '', group('최근 (7일 안 열림 12)'), flags=re.M))
        self.assertEqual(rec, [none[0], multi, arch[0], none[1], arch[1]], '최근: 날짜 최신 → id 최신')
        g = group('arch (열림 7)')
        shown = ids_of(re.sub(r'^- ', '', g, flags=re.M))
        self.assertEqual(shown, arch[2:6], '최근에 낸 것은 트랙 묶음에서 뺌')
        self.assertNotIn('{arch}', g, '묶음 이름은 줄 끝에 다시 쓰지 않음')
        self.assertIn('{arch,ops}', [ln for ln in group('최근 (7일 안 열림 12)').splitlines()
                                     if f'#{multi} ' in ln][0], '최근 묶음은 토픽을 다 적음')
        self.assertEqual(ids_of(re.sub(r'^- ', '', group('(트랙 없음) (열림 5)'), flags=re.M)), none[2:5])
        # 10절 6 ①: 여러 토픽인 할 일은 한 번만 — ops 묶음에는 다시 내지 않는다(「열림 3」 은 그대로)
        self.assertNotIn(f'#{multi} ', group('ops (열림 3)'))
        self.assertEqual(out.count(f'#{multi} '), 1)
        for i in ovpn + [imp]:
            self.assertNotIn(f'#{i} ', out)
        for mx in ('600', '1500'):
            rc, o2, err = memdb('state', '--path', self.P, '--max', mx)
            o2 = o2.rstrip('\n')
            self.assertLessEqual(len(o2), int(mx))
            self.assertTrue(o2.endswith(mc.state_footer(self.P)))
        # 4000 상한: 활동 트랙이 많아도
        for n in range(12):
            for i in range(5):
                self.ins(f'C20 많은 트랙 {n} 할 일 {i} ' + '길게 ' * 25, [f'zz{n:02d}'])
        rc, o3, err = memdb('state', '--path', self.P)
        o3 = o3.rstrip('\n')
        self.assertLessEqual(len(o3), 4000)
        self.assertEqual(o3.splitlines()[-1], mc.state_footer(self.P))

    def test_b_all_tracks_inactive(self):
        """[검토 결함] 열린 할 일이 모두 30일 비활동 트랙에만 있어도 「## 열린 할 일」 머리와 「그 밖」 줄은 나온다."""
        P = self.P + 'b'
        ids = [q("""insert into mem.items(path, kind, status, title, topics, happened_on, created_at, updated_at, hash)
                    values (%s::ltree, 'todo', 'open', %s, '{ops}', current_date - 40, now() - interval '40 days',
                            now() - interval '40 days', %s) returning id""",
                 (P, f'C20b ops 오래된 할 일 {i}', 'memdbtest-c20b-' + uuid.uuid4().hex))[0][0] for i in range(3)]
        rc, out, err = memdb('state', '--path', P)
        self.assertEqual(rc, 0, err)
        out = out.rstrip('\n')
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        self.assertRegex(out, r'(?m)^## 열린 할 일 \(3 · 표시 0 — ')
        self.assertIn('\n그 밖: ops 3\n', out + '\n')
        self.assertEqual(out.splitlines()[-1], mc.state_footer(P))
        for i in ids:
            self.assertNotIn(f'#{i} ', out)


class C21_Backfill(unittest.TestCase):
    """21. backfill: 두 번 돌려도 같은 결과. HISTORY 출처는 채움, SUMMARY 출처는 제목에 트랙이 있는 것만."""

    PZ, PW = HOOK_PATH + '.c21', CLI_PATH + '.c21'

    def ins(self, path, kind, title, source, body=None, topics=()):
        return q("""insert into mem.items(path, kind, status, title, body, source, topics, hash)
                    values (%s::ltree, %s, 'active', %s, %s, %s, %s::text[], %s) returning id""",
                 (path, kind, title, body, source, list(topics), 'memdbtest-c21-' + uuid.uuid4().hex))[0][0]

    def snap(self):
        return q('select id, topics, updated_at from mem.items where path <@ %s::ltree or path <@ %s::ltree order by id',
                 (self.PZ, self.PW))

    def backfill(self, path, *extra):
        rc, out, err = memdb('backfill-topics', '--path', path, *extra)
        self.assertEqual(rc, 0, err)
        return out

    def test_backfill(self):
        memdb('topic', 'seed')
        d = os.path.join(SCR, 'c21', 'claude-sessions')
        os.makedirs(os.path.join(d, 'details'), exist_ok=True)
        hist = os.path.join(d, 'HISTORY_arch.md')
        det = os.path.join(d, 'details', 'HISTORY_openvpn_DETAILS.md')
        summ = os.path.join(d, 'SESSION_SUMMARY.md')
        write_lines(hist, ['# HISTORY arch', '', '## 결정', '- x'], mode='w')
        write_lines(det, ['# openvpn', '- y'], mode='w')
        write_lines(summ, ['# 요약', '', '## 🎯 현재 상태', '- 상태 줄',
                           '### 최근 작업 (12-15) — infra-sizing (용량 계산) · ops (#10004)', '- 결정 줄', '- 할 일 줄',
                           '### 최근 작업 (12-14) — 디스크 정리', '- 사실 줄',
                           '### 회의록 정리 · 아키텍처 검토 · 다음 세션', '- 사실2',
                           '```', '## 코드 안 제목은 무시 ops', '```', '- 끝'], mode='w')
        Z = self.PZ
        exp = {
            self.ins(Z, 'decision', 'a', f'{hist}:3'): ['arch'],
            self.ins(Z, 'todo', 'b', f'{det}:2'): ['openvpn'],
            self.ins(Z, 'done', 'c', f'{summ}:6'): ['infra-sizing', 'ops'],
            self.ins(Z, 'fact', 'd', f'{summ}:9'): [],
            self.ins(Z, 'fact', 'e', f'{summ}:11'): ['arch', 'meeting'],     # ws 사전 「세션」 은 안 붙음
            self.ins(Z, 'todo', 'f', f'{summ}:15'): ['arch', 'meeting'],     # ``` 안 ## 은 제목 아님
            self.ins(Z, 'decision', 'g', 'PostCompact:x', body='HISTORY_net-conn.md 참고 · HISTORY_nosuch'): ['net-conn'],
            self.ins(Z, 'todo', 'h', '/x/HISTORY_nosuch.md:1'): [],
            self.ins(Z, 'fact', 'i', 'migrate:proj/claude-sessions/HISTORY_arch.md:1'): ['arch'],
            self.ins(Z, 'fact', 'j', f'{hist}:3', topics=['mcp']): ['mcp'],  # 이미 있으면 안 건드림
            self.ins(Z, 'raw', 'k', f'{d}/details/HISTORY_access-rule_DETAILS.md:9'): ['access-rule'],
            self.ins(Z, 'history', 'l', '/y/claude-sessions/HISTORY_OPENVPN.md:4'): ['openvpn'],
            self.ins(Z, 'summary', 'm', f'{summ}:5'): ['infra-sizing', 'ops'],
            self.ins(Z, 'context', 'n', f'{summ}:3'): [],
            self.ins(Z, 'fact', 'o', f'{summ}:999'): [],                   # 줄이 파일 밖
            self.ins(Z, 'fact', 'p', '/no/such/SESSION_SUMMARY.md:3'): [],
            self.ins(self.PW, 'fact', 'q', f'{summ}:11'): ['session'],       # ws 아래 항목은 ws 사전(세션 → session)
        }
        s0 = self.snap()
        out = self.backfill(Z, '--dry-run')
        out += self.backfill(self.PW, '--dry-run')
        self.assertEqual(self.snap(), s0, 'dry-run 이 바꿈')
        self.assertIn('(시험 — 바꾸지 않음) 대상(토픽 빈 항목) 15 · 채움 10/15', out)
        self.assertIn('(시험 — 바꾸지 않음) 대상(토픽 빈 항목) 1 · 채움 1/1', out)
        o1 = self.backfill(Z) + self.backfill(self.PW)
        print(f'\n  {o1}', file=sys.stderr, end='')
        got = {i: topics_of(i) for i in exp}
        self.assertEqual(got, exp)
        s1 = self.snap()
        self.assertEqual([r[2] for r in s1], [r[2] for r in s0], 'updated_at 은 그대로')
        o2 = self.backfill(Z) + self.backfill(self.PW)
        self.assertEqual(self.snap(), s1, '두 번째 실행이 바꿈')
        self.assertIn('대상(토픽 빈 항목) 5 · 채움 0/5', o2)

    def test_history_source_all_filled(self):
        """ws.proj 아래 decision · todo · done · fact 중 HISTORY 출처(사전에 있는 이름)는 100% 풀린다(dry-run, 바꾸지 않음)."""
        memdb('topic', 'seed')
        P = HOOK_PATH + '.c21h'
        d = os.path.join(SCR, 'c21h', 'claude-sessions')
        names = ['arch', 'ops', 'openvpn', 'meeting']
        for i, k in enumerate(('decision', 'todo', 'done', 'fact')):
            for n in names:
                self.ins(P, k, f'{k} {n}', f'{d}/HISTORY_{n}.md:{i + 1}')
        self.ins(P, 'fact', 'no-hist', 'PostCompact:x')
        conn = mc.connect()
        try:
            st = mc.backfill_topics(conn, P, dry_run=True)
        finally:
            conn.close()
        rows = {k: v for k, v in st['detail'].items() if k[0] == P and k[1] in ('decision', 'todo', 'done', 'fact')}
        print(f'\n  {P} dry-run: ' + ' · '.join(f'{k[1]}/{k[2]} {v[1]}/{v[0]}' for k, v in sorted(rows.items())),
              file=sys.stderr, end='')
        hist = {k: v for k, v in rows.items() if k[2] == 'HISTORY'}
        self.assertEqual(len(hist), 4)
        for k, v in hist.items():
            self.assertEqual(v, [4, 4], k)
        self.assertEqual(q("select count(*) from mem.items where path = %s::ltree and topics <> '{}'", (P,))[0][0], 0,
                         'dry-run 이 바꿈')


class C22_AncestorDict(unittest.TestCase):
    """22. 조상 사전: path ws.proj.vpn.gw-install 에서 arch 가 ws.proj 사전으로 풀림."""

    def test_ancestor(self):
        memdb('topic', 'seed')
        p = 'ws.proj.vpn.gw-install'
        conn = mc.connect()
        try:
            self.assertEqual(mc.resolve_topics(conn, p, ['arch']), ['arch'])
            self.assertEqual(mc.resolve_topics(conn, p, '아키텍처, ARCH ,ovpn'), ['arch', 'openvpn'])
            self.assertEqual(mc.resolve_topics(conn, p, ['세션']), ['session'], 'ws 사전까지 올라감')
            rows = mc.topic_rows(conn, p)
            self.assertEqual([r[0] for r in rows if r[1] == 'arch'], ['ws.proj'])
            with self.assertRaises(mc.MemdbError) as cm:
                mc.resolve_topics(conn, 'ws', ['arch'])          # ws 에는 arch 가 없다(자손 사전은 안 봄)
            self.assertIn('모르는 토픽: arch', str(cm.exception))
            self.assertEqual(mc.resolve_topics(conn, 'ws.proj', ['문서']), ['docs'])
        finally:
            conn.rollback()
            conn.close()
        rc, out, err = memdb('find', '--path', p, '--topic', '아키텍처', '-n', '1')
        self.assertEqual(rc, 0, err)


# ================================================================ 9절 품질 시험 개선 24–28

def ins_item(path, kind, title, body=None, source=None, status=None, issue=None, topics=(), days_ago=0,
             happened_ago=None, tag='c9'):
    """시험 항목 하나를 직접 넣는다(created_at · happened_on 을 정할 수 있게). 반환 id."""
    status = status or ('open' if kind == 'todo' else 'active')
    happened_ago = days_ago if happened_ago is None else happened_ago
    return q("""insert into mem.items(path, kind, status, title, body, source, issue, topics, happened_on,
                                      created_at, updated_at, hash)
                values (%s::ltree, %s, %s, %s, %s, %s, %s, %s::text[], current_date - %s,
                        now() - make_interval(days => %s), now() - make_interval(days => %s), %s) returning id""",
             (path, kind, status, title, body, source, issue, list(topics), happened_ago, days_ago, days_ago,
              f'memdbtest-{tag}-' + uuid.uuid4().hex))[0][0]


def title_of(iid):
    return q('select title from mem.items where id = %s', (iid,))[0][0]


MD24 = ['# HISTORY tls',                                  # 1
        '',                                                # 2
        '## 2026-09-15 TLS 점검 — TC-03–TC-08 동시 실패',    # 3
        '### 현상',                                         # 4
        '- 도커 컨테이너 로그 설정 누락 (#10003)',           # 5
        '### 2. 한 일',                                      # 6
        '- 도커 로그 설정 파일 추가',                        # 7
        '## 다음',                                           # 8
        '### 확인',                                          # 9
        '- docker logs 로 확인',                             # 10
        '```',                                             # 11
        '## 코드 안 제목',                                    # 12 (``` 안 — 제목 아님)
        '```',                                             # 13
        '### 결정 (사용자)',                                  # 14
        '- 유지',                                            # 15
        '### TLS 점검 상세 기록 정리',                         # 16
        '- x']                                             # 17


class C24_Retitle(unittest.TestCase):
    """24. retitle: 「현상」 → 「TLS 점검 … · 현상 [#10003]」 꼴, 멱등, dry-run 은 바꾸지 않음. import 도 같은 규칙."""

    P = CLI_PATH + '.c24'

    def snap(self):
        return q('select id, title, hash, updated_at from mem.items where path <@ %s::ltree order by id', (self.P,))

    def test_a_retitle(self):
        d = os.path.join(SCR, 'c24', 'claude-sessions')
        os.makedirs(d, exist_ok=True)
        hist = os.path.join(d, 'HISTORY_tls.md')
        write_lines(hist, MD24, mode='w')
        top = os.path.join(d, 'HISTORY_top.md')
        long_parent = '아주 긴 상위 제목 ' + '가나다라마바사 ' * 30
        write_lines(top, ['## 흐름', '- a', f'## {long_parent}', '### 흐름', '- b #10001'], mode='w')
        P = self.P
        a = ins_item(P, 'history', '현상', '- 도커 컨테이너 로그 설정 누락 (#10003)', f'{hist}:4', tag='c24')
        b = ins_item(P, 'raw', '2. 한 일', '- 도커 로그 설정 파일 추가', f'{hist}:6', tag='c24')
        # 본문은 import 가 자른 그대로(``` 안 # 줄까지) — retitle 은 출처 절 본문과 대조한다
        c = ins_item(P, 'summary', '확인', '- docker logs 로 확인\n```\n## 코드 안 제목\n```', f'{hist}:9', tag='c24')
        dd = ins_item(P, 'history', '결정 (사용자)', '- 유지', f'{hist}:14', tag='c24')
        e = ins_item(P, 'history', 'TLS 점검 상세 기록 정리', '- x', f'{hist}:16', tag='c24')
        f = ins_item(P, 'fact', '현상', None, f'{hist}:4', tag='c24')                       # kind 밖
        g = ins_item(P, 'history', '현상', None, f'{hist}:9', tag='c24')                    # 줄 불일치
        h = ins_item(P, 'history', '현상', None, '/no/such/HISTORY_x.md:3', tag='c24')      # 파일 없음
        i = ins_item(P, 'raw', '흐름', '- b #10001', f'{top}:4', tag='c24')                 # 긴 상위 제목
        k = ins_item(P, 'history', '흐름', '- a', f'{top}:1', tag='c24')                    # 상위 제목 없음 → 파일 이름
        s0 = self.snap()
        rc, out, err = memdb('retitle', '--path', P, '--dry-run')
        self.assertEqual(rc, 0, err)
        print(f'\n  dry-run: {out.strip()}', file=sys.stderr, end='')
        self.assertEqual(self.snap(), s0, 'dry-run 이 바꿈')
        self.assertIn('(시험 — 바꾸지 않음) 대상 9 · 일반 제목 8 · 바꿈 6', out)
        self.assertIn('파일 없음 1 · 줄 불일치(이미 고침 · 파일 바뀜) 1', out)
        self.assertEqual(len([x for x in out.splitlines() if x.startswith('#')]), 6)
        for x in out.splitlines():
            self.assertLessEqual(len(x), 160)
        rc, out, err = memdb('retitle', '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertIn('바꿈 6', out)
        self.assertRegex(title_of(a), r'^2026-09-15 TLS 점검 — TC-03–TC-08 동시 실패 · 현상 \[#10003\]$')
        self.assertEqual(title_of(b), '2026-09-15 TLS 점검 — TC-03–TC-08 동시 실패 · 2. 한 일')
        self.assertEqual(title_of(c), 'HISTORY tls · 다음 · 확인', '부모가 일반 머리말이면 한 단계 더')
        self.assertEqual(title_of(dd), 'HISTORY tls · 다음 · 결정 (사용자)', '``` 안 제목은 부모가 아님')
        self.assertEqual(title_of(e), 'TLS 점검 상세 기록 정리')
        self.assertEqual(title_of(f), '현상')
        self.assertEqual(title_of(g), '현상')
        self.assertEqual(title_of(h), '현상')
        ti = title_of(i)
        self.assertLessEqual(len(ti), 150)
        self.assertTrue(ti.startswith('아주 긴 상위 제목 ') and ti.endswith('… · 흐름 [#10001]'), ti)
        self.assertEqual(title_of(k), 'HISTORY_top · 흐름')
        s1 = self.snap()
        self.assertEqual([(r[0], r[2], r[3]) for r in s1], [(r[0], r[2], r[3]) for r in s0], 'hash · updated_at 그대로')
        rc, out, err = memdb('retitle', '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertIn('바꿈 0', out)
        self.assertEqual(self.snap(), s1, '두 번째 실행이 바꿈(멱등 아님)')

    def test_c_shifted_file(self):
        """[검토 결함] 파일을 다시 써서 출처 줄에 같은 이름의 일반 머리말이 다른 절 아래로 왔으면 고치지 않는다(본문 대조)."""
        P = self.P + 'c'
        d = os.path.join(SCR, 'c24c', 'claude-sessions')
        os.makedirs(d, exist_ok=True)
        fp = os.path.join(d, 'SESSION_SUMMARY.md')
        # 가져올 때의 파일: 5행 「### 결정」 은 12-01 절 아래
        long_done = '- 12-01 한 일: 게이트웨이 설정 파일을 정리하고 접속 시험을 마침, 운영망 반영은 다음 주 ' * 2
        write_lines(fp, ['# 세션 요약', '', '## 2026-12-01 VPN 정리', '- a', '### 결정', '- 12-01 결정 내용 kq24',
                         '### 한 일', long_done], mode='w')
        old = ins_item(P, 'summary', '결정', '- 12-01 결정 내용 kq24', f'{fp}:5', tag='c24')
        # 저장 때마다 같은 틀로 다시 씀: 5행 「### 결정」 이 이제 12-15 절 아래
        write_lines(fp, ['# 세션 요약', '', '## 2026-12-15 TLS 점검', '- b', '### 결정', '- 12-15 다른 결정'], mode='w')
        # 같은 절을 몇 글자 고친 것(긴 본문)은 같은 절로 본다
        fp2 = os.path.join(d, 'HISTORY_ops.md')
        write_lines(fp2, ['## 2026-12-01 VPN 정리', '### 한 일', long_done + ' (확인)'], mode='w')
        same = ins_item(P, 'history', '한 일', long_done, f'{fp2}:2', tag='c24')
        short = ins_item(P, 'history', '한 일', '- 12-01 한 일', f'{fp2}:2', tag='c24')   # 짧은 본문은 같아야만
        rc, out, err = memdb('retitle', '--path', P)
        self.assertEqual(rc, 0, err)
        print(f'\n  {out.strip().splitlines()[0]}', file=sys.stderr, end='')
        self.assertIn('바꿈 1 ', out)
        self.assertIn('줄 불일치(이미 고침 · 파일 바뀜) 2', out)
        self.assertEqual(title_of(old), '결정', '다른 날 절의 제목을 붙이면 안 됨')
        self.assertEqual(title_of(short), '한 일')
        self.assertEqual(title_of(same), '2026-12-01 VPN 정리 · 한 일')

    def test_b_import_same_rule(self):
        """import 도 같은 규칙으로 제목을 만들고, 9절 이전 해시(원래 제목)와 같아 다시 가져와도 중복 없음."""
        root = os.path.join(SCR, 'c24imp')
        d = os.path.join(root, 'claude-sessions')
        os.makedirs(d, exist_ok=True)
        hist = os.path.join(d, 'HISTORY_tls.md')
        write_lines(hist, MD24, mode='w')
        ipath = mc.dir_to_ltree(root)
        self.assertTrue(ipath.startswith('ext.'), ipath)
        # 9절 이전 import 가 넣은 행(원래 제목 · 그 해시)을 흉내
        body5 = '- 도커 컨테이너 로그 설정 누락 (#10003)'
        h_old = __import__('hashlib').sha1(f'{ipath}\n{hist}:4\n현상\n{body5}'.encode()).hexdigest()
        q("""insert into mem.items(path, kind, status, title, body, source, hash)
             values (%s::ltree, 'history', 'active', '현상', %s, %s, %s)""", (ipath, body5, f'{hist}:4', h_old))
        conn = mc.connect()
        try:
            st1 = mc.import_dirs(conn, [root])
            st2 = mc.import_dirs(conn, [root])
            rows = dict(q('select source, title from mem.items where path = %s::ltree', (ipath,)))
            n_src4 = q('select count(*) from mem.items where path = %s::ltree and source = %s', (ipath, f'{hist}:4'))[0][0]
        finally:
            conn.close()
            q('delete from mem.items where path <@ %s::ltree', (ipath,))
        print(f'\n  import: {st1["items"]} 항목 새로 {st1["new"]} · 두 번째 새로 {st2["new"]}', file=sys.stderr, end='')
        self.assertEqual(st2['new'], 0)
        self.assertEqual(st1['new'], st1['items'] - 1, '9절 이전에 넣은 행은 다시 안 넣음')
        self.assertEqual(n_src4, 1)
        self.assertEqual(rows[f'{hist}:4'], '현상', '이미 있던 행은 import 가 고치지 않음(retitle 몫)')
        self.assertEqual(rows[f'{hist}:6'], '2026-09-15 TLS 점검 — TC-03–TC-08 동시 실패 · 2. 한 일')
        self.assertEqual(rows[f'{hist}:9'], 'HISTORY tls · 다음 · 확인')
        self.assertEqual(rows[f'{hist}:16'], 'TLS 점검 상세 기록 정리')


class C25_FindFallback(unittest.TestCase):
    """25. find: 「TLS 도커」 0건이던 것이 OR · history 로(retitle 뒤) #10003 관련 항목을 상위 5 안에. 순위 · kind 줄."""

    P = CLI_PATH + '.c25'

    def find(self, *args):
        rc, out, err = memdb('find', *args, '--path', self.P)
        self.assertEqual(rc, 0, err)
        for x in out.splitlines():
            self.assertLessEqual(len(x), 160)
        return out.strip().splitlines()

    @staticmethod
    def ids(lines):
        return [int(m.group(1)) for x in lines for m in [re.match(r'#(\d+) ', x)] if m]

    def test_fallback(self):
        P = self.P
        d = os.path.join(SCR, 'c25', 'claude-sessions')
        os.makedirs(d, exist_ok=True)
        hist = os.path.join(d, 'HISTORY_tls.md')
        write_lines(hist, MD24, mode='w')
        h1 = ins_item(P, 'history', '현상', '- 도커 컨테이너 로그 설정 누락 (#10003)', f'{hist}:4', days_ago=90, tag='c25')
        h2 = ins_item(P, 'history', '2. 한 일', '- 로그 설정 파일 추가', f'{hist}:6', days_ago=90, tag='c25')
        noise = [ins_item(P, 'fact', f'C25 도커 정리 {n}', '이미지 정리', tag='c25') for n in range(6)]
        # 지금까지의 find(AND 만) → 0건
        conn = mc.connect()
        try:
            rows, _ = mc.find_items(conn, ['TLS', '도커'], P)
        finally:
            conn.close()
        self.assertEqual(rows, [], '전제: retitle 전 AND 는 0건')
        before = self.find('TLS', '도커')
        self.assertEqual(before[0], '(AND 0건 → OR)', before)
        mine = set(noise) | {h1, h2}      # 기본 범위에 조상(ws) 항목도 들어오므로 내 것만 견준다
        self.assertEqual([i for i in self.ids(before) if i in mine][:5], noise[::-1][:5],
                         'retitle 전에는 제목에 도커가 있는 것이 위')
        self.assertNotIn(h1, self.ids(before))
        rc, out, err = memdb('retitle', '--path', P)
        self.assertEqual(rc, 0, err)
        after = self.find('TLS', '도커')
        print('\n' + '\n'.join('    ' + x for x in after), file=sys.stderr, end='')
        self.assertNotIn('(AND 0건 → OR)', after)
        self.assertIn(h1, self.ids(after)[:5])
        self.assertIn('[#10003]', [x for x in after if x.startswith(f'#{h1} ')][0])
        self.assertTrue(any(x == '맞은 종류: history 1' for x in after), after)
        # OR: 없는 낱말이 섞여도 제목에 낱말이 많이 맞는 #10003 항목이 1위
        orr = self.find('TLS', 'TC-08', '도커', '없는낱말q25')
        self.assertEqual(orr[0], '(AND 0건 → OR)')
        self.assertEqual(self.ids(orr)[0], h1, orr)
        # 지난 기록: 기본 범위(active/open)에 없으면 done · superseded 까지
        old = ins_item(P, 'decision', 'C25 규칙 기본값kq25 유지kq25 #10003', status='superseded', tag='c25')
        hist1 = self.find('기본값kq25', '유지kq25')
        self.assertEqual(hist1[0], '(지난 기록에서)', hist1)
        self.assertEqual(self.ids(hist1), [old])
        hist2 = self.find('기본값kq25', '없는낱말q25')
        self.assertEqual(hist2[0], '(AND 0건 → OR · 지난 기록에서)', hist2)
        self.assertEqual(self.ids(hist2), [old])
        explicit = self.find('기본값kq25', '--history')
        self.assertEqual(self.ids(explicit), [old])
        self.assertNotIn('(지난 기록에서)', explicit, '--history 를 직접 주면 표시 없음')
        self.assertEqual(self.find('없는낱말q25'), ['(없음)'])
        # 순위: 제목 일치 > 본문 일치(본문만 맞은 것이 더 새것이어도)
        tok = 'zq25' + uuid.uuid4().hex[:5]
        t_old = ins_item(P, 'fact', f'{tok} 제목에 있음', None, days_ago=30, tag='c25')
        b_new = ins_item(P, 'fact', 'C25 다른 제목', f'본문에만 {tok}', tag='c25')
        self.assertEqual(self.ids(self.find(tok))[:2], [t_old, b_new])


class C26_SupersedeTrail(unittest.TestCase):
    """26. supersede 결정 경과 줄, 멱등. wrap · PostCompact 의 「(처음 X → 바뀜)」은 본문에 그대로."""

    P = CLI_PATH + '.c26'

    def body(self, iid):
        return q('select coalesce(body, \'\') from mem.items where id = %s', (iid,))[0][0]

    def test_trail(self):
        P = self.P
        rc, o, e = memdb('add', '--kind', 'decision', '--title', 'C26 배포는 A 서버 먼저', '--date', '2026-12-01',
                         '--path', P)
        old = ids_of(o)[0]
        rc, o, e = memdb('add', '--kind', 'decision', '--title', 'C26 배포는 B 서버 먼저', '--body', '이유: 부하',
                         '--path', P)
        new = ids_of(o)[0]
        rc, out, err = memdb('supersede', str(old), str(new))
        self.assertEqual(rc, 0, err)
        self.assertIn('경과 줄 붙임', out)
        line = f'경과: #{old} C26 배포는 A 서버 먼저 (2026-12-01) → 바뀜'
        self.assertEqual(self.body(new), '이유: 부하\n' + line)
        self.assertEqual(q('select status, superseded_by from mem.items where id = %s', (old,))[0], ('superseded', new))
        rc, out, err = memdb('supersede', f'#{old}', f'#{new}')
        self.assertEqual(rc, 0, err)
        self.assertNotIn('경과 줄 붙임', out)
        self.assertEqual(self.body(new).count(f'경과: #{old} '), 1, '멱등')
        # NEW 가 decision 이 아니면 붙이지 않음
        rc, o, e = memdb('add', '--kind', 'fact', '--title', 'C26 사실 새것', '--path', P)
        f_new = ids_of(o)[0]
        rc, o, e = memdb('add', '--kind', 'fact', '--title', 'C26 사실 옛것', '--path', P)
        f_old = ids_of(o)[0]
        rc, out, err = memdb('supersede', str(f_old), str(f_new))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.body(f_new), '')
        rc, out, err = memdb('supersede', str(new), str(new))
        self.assertEqual(rc, 1)
        # wrap · PostCompact: 「(처음 X → 바뀜)」
        dline = 'C26 롤백은 스냅숏으로 (처음 수동 복구 → 바뀜) — 이유: 시간 — 정한 사람: 사용자'
        text = f'요약 C26\n## 현재 상태\n- C26 상태\n## 결정\n- {dline}\n- C26 보통 결정\n## 할 일\n- 없음\n## 끝난 일\n- 없음\n'
        for path, run in ((P, lambda: memdb('wrap', '--path', P, stdin=text)), (HOOK_PATH + '.c26', None)):
            if run is None:
                sid = new_sid('c26')
                register(sid, path=path)
                run = lambda: run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid,
                                        'cwd': CWD_PROJ, 'compact_summary': text})
            for n in range(2):
                r = run()
                self.assertEqual(r[0], 0)
                got = q("""select title, coalesce(body, '') from mem.items where path = %s::ltree and kind = 'decision'
                           order by title""", (path,))
                got = dict(g for g in got if g[0].startswith('C26 롤백') or g[0] == 'C26 보통 결정')
                self.assertEqual(got, {dline: dline + '\n경과: 처음 수동 복구 → 바뀜', 'C26 보통 결정': ''},
                                 (path, n))


class C27_StateSections(unittest.TestCase):
    """27. state: 기한 할 일이 맨 위, 주의 · 하위 경로 최근 · 최근 요약 현재 상태 줄, ≤4000, 꼬리, 잘림 순서."""

    P = HOOK_PATH + '.c27'

    def setUp(self):
        P = self.P
        today = dt.date.today()
        due1 = today + dt.timedelta(days=3)
        due2 = today + dt.timedelta(days=10)
        past = today - dt.timedelta(days=3)
        self.ctx = ins_item(P, 'context', 'C27 지금 상태', '- C27 상태 줄 가\n- C27 상태 줄 나', tag='c27')
        ins_item(P, 'summary', '요약 C27', '요약\n## 현재 상태\n- C27 상태 줄 가\n- [arch] C27 요약 줄 다\n'
                 '- C27 요약 줄 라\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- 없음', tag='c27')
        ins_item(P, 'summary', '옛 요약 C27', '## 현재 상태\n- C27 옛 요약 줄', days_ago=5, tag='c27')
        self.t_new = ins_item(P, 'todo', 'C27 새 할 일', tag='c27')
        self.t_wait = ins_item(P, 'todo', 'C27 고객 회신 답 대기 #45678', days_ago=2, tag='c27')
        self.t_due2 = ins_item(P, 'todo', 'C27 점검 일정', f'점검일 {due2.month:02d}/{due2.day:02d}', days_ago=4,
                               tag='c27')
        self.t_due1 = ins_item(P, 'todo', f'C27 배포 스크립트 롤백 순서 정리 기한 {due1:%m-%d}', days_ago=6, tag='c27')
        self.t_past = ins_item(P, 'todo', f'C27 기한 지난 것 기한 {past:%m-%d}', days_ago=1, tag='c27')
        self.t_ops = [ins_item(P, 'todo', f'C27 운영 할 일 {n} ' + '길게 ' * 12, topics=['ops'], days_ago=n, tag='c27')
                      for n in range(5)]
        ins_item(P, 'todo', 'C27 오래된 트랙 할 일', topics=['zz27old'], days_ago=40, tag='c27')
        self.c_issue = ins_item(P, 'fact', 'C27 프로덕션 테이블 지우면 안 됨 #45678', tag='c27')
        self.c_word = ins_item(P, 'fact', 'C27 주의: 배포 스크립트 롤백 순서는 역순', days_ago=1, tag='c27')
        self.c_none = ins_item(P, 'fact', 'C27 금지 무관한 사실 키보드', tag='c27')
        self.c_nokw = ins_item(P, 'fact', 'C27 배포 스크립트 롤백 순서 메모', tag='c27')
        long_dec = 'C27 결정 ' + '가나다 ' * 15 + '— 이유: ' + '라마바 ' * 20 + '— 정한 사람: 사용자'
        self.d_long = ins_item(P, 'decision', long_dec, tag='c27')
        self.decs = [ins_item(P, 'decision', f'C27 결정 {n} ' + '길게 ' * 25, days_ago=n, tag='c27') for n in range(1, 6)]
        S = P + '.sub'
        self.subs = [ins_item(S, 'todo', 'C27 하위 할 일', tag='c27'),
                     ins_item(S, 'decision', 'C27 하위 결정', tag='c27'),
                     ins_item(S, 'context', 'C27 하위 상태', tag='c27'),
                     ins_item(S, 'decision', 'C27 하위 옛 결정', days_ago=3, tag='c27'),
                     ins_item(S, 'todo', 'C27 하위 끝난 할 일', status='done', tag='c27')]
        # 하위 항목은 만든 순서(id)로 최신 — 같은 초에 넣었으니 id 역순
        self.sub_shown = sorted(self.subs[:3], reverse=True)

    def state(self, mx=4000):
        conn = mc.connect()
        try:
            return mc.state_text(conn, self.P, mx)
        finally:
            conn.close()

    @staticmethod
    def sections(text):
        out, cur = {}, None
        for ln in text.splitlines():
            if ln.startswith('## '):
                cur = ln[3:].split(' (', 1)[0]
                out[cur] = []
            elif cur and ln.startswith('그 밖: '):
                out['그 밖'] = [ln]
            elif cur and not ln.startswith('더 찾기: '):
                out[cur].append(ln)
        return out

    def test_a_sections(self):
        rc, out, err = memdb('state', '--path', self.P)
        self.assertEqual(rc, 0, err)
        out = out.rstrip('\n')
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        self.assertLessEqual(len(out), 4000)
        self.assertEqual(out.splitlines()[-1], mc.state_footer(self.P))
        heads = [ln[3:].split(' (', 1)[0] for ln in out.splitlines() if ln.startswith('## ')]
        self.assertEqual(heads, ['지금 상태', '주의', '열린 할 일', '최근 결정', '하위 경로 최근'])
        sec = self.sections(out)
        # 지금 상태 + 최근 요약의 현재 상태 줄(중복 뺌, 5일 전 요약은 안 씀)
        self.assertEqual(out.count('C27 상태 줄 가'), 1)
        self.assertIn('- [arch] C27 요약 줄 다', sec['지금 상태'])
        self.assertIn('- C27 요약 줄 라', sec['지금 상태'])
        self.assertNotIn('옛 요약', out)
        # 열린 할 일: 기한(가까운 것부터) → 답 대기 → 최신. 기한 든 묶음이 맨 위 — 11절 2 뒤로는 기한 할 일이 모두
        # 7일 안에 생겨 「### 최근」 묶음(≤5, 같은 순서)에 든다(같은 날 ops0 · t_new 는 id 최신 먼저)
        items = ids_of(re.sub(r'^- ', '', '\n'.join(sec['열린 할 일']), flags=re.M))
        self.assertEqual(items[:5], [self.t_due1, self.t_due2, self.t_wait, self.t_ops[0], self.t_new],
                         sec['열린 할 일'])
        self.assertTrue(sec['열린 할 일'][0].startswith('### 최근 (7일 안 열림 '), sec['열린 할 일'][:2])
        self.assertEqual(len(items), len(set(items)), '같은 할 일 두 번')
        self.assertEqual(sec['그 밖'], ['그 밖: zz27old 1'])
        # 주의: 일감 번호 겹침 · 낱말 3개 이상 겹침만
        cau = ids_of(re.sub(r'^- ', '', '\n'.join(sec['주의']), flags=re.M))
        self.assertEqual(set(cau), {self.c_issue, self.c_word})
        self.assertLessEqual(len(sec['주의']), 3)
        # 결정 줄: 「— 이유」 앞까지, 「…」 없음
        dl = [x for x in sec['최근 결정'] if f'#{self.d_long} ' in x][0]
        self.assertNotIn('이유', dl)
        self.assertNotIn('…', dl)
        self.assertLessEqual(len(dl), 162)
        # 하위 경로 최근: 48시간 안 · open/active 만 · 최신순 · ≤3
        self.assertEqual(ids_of(re.sub(r'^- ', '', '\n'.join(sec['하위 경로 최근']), flags=re.M)), self.sub_shown)
        for ln in out.splitlines():
            self.assertLessEqual(len(ln), 162, ln)

    def test_b_cut_order(self):
        full = self.state(4000)
        fs = self.sections(full)
        order = ['하위 경로 최근', '그 밖', '최근 결정', '주의', '열린 할 일', '지금 상태']
        for k in order:
            self.assertTrue(fs.get(k), (k, full))
        seen = []
        for mx in range(len(full), 200, -37):
            t = self.state(mx)
            self.assertLessEqual(len(t), mx)
            self.assertEqual(t.splitlines()[-1], mc.state_footer(self.P), mx)
            s = self.sections(t)
            n = [len(s.get(k, [])) for k in order]
            seen.append((n, '지금 상태' in s))
            for i in range(len(order)):
                if n[i]:
                    for j in range(i + 1, len(order) - 1):    # 앞 것이 남아 있으면 뒤 것은 온전해야
                        self.assertEqual(n[j], len(fs[order[j]]), (mx, order[i], order[j], n))
        self.assertTrue(any(x[0][:-1] == [0] * 5 and x[1] for x in seen), '끝에는 지금 상태만 남아야')
        steps = [x[0] for i, x in enumerate(seen) if i == 0 or x[0] != seen[i - 1][0]]
        print(f'\n  잘림 단계(줄 수 {order}): ' + ' → '.join(map(str, steps[:3] + ['…'] + steps[-3:])),
              file=sys.stderr, end='')

    def test_c_long_context_cut_late(self):
        """[검토 결함] 지금 상태 본문은 하위 경로 최근 · 그 밖 · 결정 · 주의를 다 버리기 전에는 잘리지 않는다.
        그 뒤에도 넘치면 할 일을 버리기 전에 본문을 STATE_CTX_MIN(또는 max/3)까지만 줄이고(판정 기준 4), 할 일 ·
        요약 줄을 다 버린 뒤에야 그 아래로 자른다."""
        body = '\n'.join(f'- C27 긴 상태 줄 {n:03d} ' + '가나다라 ' * 6 for n in range(100))[:3000]
        ctx2 = ins_item(self.P, 'context', 'C27 긴 지금 상태', body, tag='c27')
        early = ['하위 경로 최근', '그 밖', '최근 결정', '주의']
        full = self.sections(self.state(100000))
        self.assertIn(body, '\n'.join(full['지금 상태']))
        cut_seen = whole_seen = False
        for mx in range(len(self.state(100000)), 600, -50):
            t = self.state(mx)
            self.assertLessEqual(len(t), mx)
            self.assertEqual(t.splitlines()[-1], mc.state_footer(self.P))
            self.assertIn(f'## 지금 상태 (#{ctx2} ', t)
            s = self.sections(t)
            n = [len(s.get(k, [])) for k in early]
            for i in range(len(early)):           # 버리는 순서: 앞 것이 남아 있으면 뒤 것은 온전
                if n[i]:
                    for j in range(i + 1, len(early)):
                        self.assertEqual(n[j], len(full[early[j]]), (mx, early[i], early[j], n))
            cut = f'(잘림, memdb show {ctx2})' in t
            if not cut:
                self.assertIn(body, t, mx)
                whole_seen = True
                continue
            cut_seen = True
            self.assertEqual(sum(n), 0, f'{mx}: 앞 절이 남았는데 본문을 자름 {n}')
            shown = '\n'.join(s['지금 상태'])
            kept = len(shown.split(f'… (잘림, memdb show {ctx2})')[0])
            floor = min(mc.STATE_CTX_MIN, (mx - len(mc.state_footer(self.P)) - 1) // 3)
            if kept < floor - 60:                  # 바닥 아래로 잘렸으면 할 일 · 요약 줄은 이미 다 버렸어야
                self.assertFalse(s.get('열린 할 일'), (mx, kept, floor))
            elif mx >= 2000:                       # 바닥까지만 줄였으면 할 일은 남아 있어야(판정 기준 4)
                self.assertTrue(s.get('열린 할 일'), (mx, kept, floor))
        self.assertTrue(whole_seen and cut_seen)
        t = self.state(4000)
        self.assertIn('열린 할 일', t, '긴 본문이 할 일을 다 밀어내면 안 됨')
        print(f'\n  max 4000: 줄 수 {[len(self.sections(t).get(k, [])) for k in early + ["열린 할 일"]]}',
              file=sys.stderr, end='')


class C28_DedupeTodos(unittest.TestCase):
    """28. dedupe-todos: 시험 쌍이 합쳐지고 다른 일감끼리는 안 합침."""

    P = CLI_PATH + '.c28'

    def st(self, iid):
        return q('select status, superseded_by, coalesce(body, \'\') from mem.items where id = %s', (iid,))[0]

    def test_dedupe(self):
        P = self.P
        a1 = ins_item(P, 'todo', 'C28 VPN 설정 문서 갱신 — 운영망 반영', issue='#41111', days_ago=5, tag='c28')
        a2 = ins_item(P, 'todo', 'C28 VPN 설정 문서 갱신 운영망 반영하기', issue='#41111', days_ago=1, tag='c28')
        b = ins_item(P, 'todo', 'C28 VPN 설정 문서 갱신 — 운영망 반영', issue='#42222', days_ago=3, tag='c28')
        c1 = ins_item(P, 'todo', 'C28 로그 보관 주기 30일로 변경 검토', days_ago=9, tag='c28')
        c2 = ins_item(P, 'todo', '(오래됨) C28 로그 보관 주기 30일 변경 검토 요청', days_ago=2, tag='c28')
        c3 = ins_item(P + '.x', 'todo', 'C28 로그 보관 주기 30일로 변경 검토', days_ago=1, tag='c28')
        d = ins_item(P, 'todo', 'C28 전혀 다른 할 일 키보드 교체', days_ago=1, tag='c28')
        e = ins_item(P, 'todo', 'C28 로그 보관 주기 30일로 변경 검토', issue='#43333', days_ago=1, tag='c28')
        done = ins_item(P, 'todo', 'C28 VPN 설정 문서 갱신 운영망 반영', issue='#41111', status='done', tag='c28')
        self.assertGreaterEqual(mc.title_sim(q('select title from mem.items where id=%s', (a1,))[0][0],
                                             q('select title from mem.items where id=%s', (a2,))[0][0]), 0.6)
        snap = lambda: q('select id, status, superseded_by, body from mem.items where path <@ %s::ltree order by id', (P,))
        s0 = snap()
        rc, out, err = memdb('dedupe-todos', '--path', P, '--dry-run')
        self.assertEqual(rc, 0, err)
        print(f'\n  {out.strip()}', file=sys.stderr, end='')
        self.assertEqual(snap(), s0, 'dry-run 이 바꿈')
        self.assertIn('(시험 — 바꾸지 않음) 합칠 쌍 2', out)
        pairs = re.findall(r'^#(\d+) → #(\d+) ', out, re.M)
        self.assertEqual({(int(x), int(y)) for x, y in pairs}, {(a1, a2), (c1, c2)})
        rc, out, err = memdb('dedupe-todos', '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.st(a1)[:2], ('superseded', a2))
        self.assertEqual(self.st(c1)[:2], ('superseded', c2))
        self.assertIn(f'합침 #{a1} ', self.st(a2)[2])
        self.assertIn(f'합침 #{c1} ', self.st(c2)[2])
        for i in (a2, b, c2, c3, d, e):
            self.assertEqual(self.st(i)[0], 'open', i)
        self.assertEqual(self.st(done)[0], 'done')
        s1 = snap()
        rc, out, err = memdb('dedupe-todos', '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertIn('합칠 쌍 없음', out)
        self.assertEqual(snap(), s1, '두 번째 실행이 바꿈')
        self.assertEqual(self.st(a2)[2].count(f'합침 #{a1} '), 1)

    def test_issue_in_title(self):
        """[검토 결함] --issue 없이 제목에만 일감 번호를 쓴 할 일: 번호가 다르면 안 합치고, 칸 · 제목으로 같으면 합친다."""
        P = self.P + 'b'

        def add(title, issue=None):
            args = ['add', '--kind', 'todo', '--title', title, '--path', P] + (['--issue', issue] if issue else [])
            rc, o, e = memdb(*args)
            self.assertEqual(rc, 0, e)
            return ids_of(o)[0]
        x1 = add('#41111 VPN 설정 문서 갱신 운영망 반영')
        x2 = add('#42222 VPN 설정 문서 갱신 운영망 반영')
        y1 = add('C28b 로그 수집기 재기동 절차 문서화', issue='#44444')
        y2 = add('C28b 로그 수집기 재기동 절차 문서화하기 #44444')
        z1 = add('C28b 인증서 갱신 스크립트 점검 #45555 #46666', issue='#47777')
        z2 = add('C28b 인증서 갱신 스크립트 점검하기 #48888', issue='#47777')
        self.assertEqual(q('select issue from mem.items where id = %s', (x1,))[0][0], None, '전제: issue 칸 비어 있음')
        rc, out, err = memdb('dedupe-todos', '--path', P, '--dry-run')
        self.assertEqual(rc, 0, err)
        print(f'\n  {out.strip()}', file=sys.stderr, end='')
        pairs = {(int(a), int(b)) for a, b in re.findall(r'^#(\d+) → #(\d+) ', out, re.M)}
        self.assertEqual(pairs, {(y1, y2)}, out)
        for i in (x1, x2, z1, z2):
            self.assertNotIn(f'#{i} ', out)


# ================================================================ 10절 검색 토큰 최소화 30–33 · 35 · 36

def sfind(path, query, scope='down', **kw):
    """mem.search 를 그대로 부른다 → [(id, stage, hits, score, total)]."""
    extra = ''.join(f', {k} => %s' for k in kw)
    return q(f"""select id, stage, hits, score, total from mem.search(%s::ltree, %s, p_scope => %s{extra})""",
             (path, query, scope, *kw.values()))


def tok(prefix):
    return prefix + uuid.uuid4().hex[:6]


class C30_QueryTerms(unittest.TestCase):
    """30. query_terms: 불용어 · 조사 · 어미 제거, #숫자 → 일감 번호, 같은 말 canon."""

    def terms(self, text):
        return q('select term, canon, alts, issue from mem.query_terms(%s) order by ord', (text,))

    def test_terms(self):
        t = self.terms('지난번 TLS 도커 점검 왜 실패로 떴었지?')
        self.assertEqual([x[0] for x in t], ['tls', '도커', '점검', '실패'])
        self.assertEqual(t[1][1], 'docker')
        self.assertIn('docker', t[1][2])
        self.assertTrue(all(x[3] is None for x in t))
        t = self.terms('#10002 어떻게 됐지')
        self.assertEqual(t, [('#10002', '#10002', ['#10002'], '#10002')])
        self.assertEqual([x[0] for x in self.terms('memdb 왜 PostgreSQL 로 했지')], ['memdb', 'postgresql'])
        self.assertEqual([x[0] for x in self.terms('서버에서도 게이트웨이를 설정하는 거 TC-08.')],
                         ['서버', '게이트웨이', '설정', 'tc-08'])
        self.assertEqual(self.terms('도커 docker Docker'), [('도커', 'docker', ['도커', 'docker'], None)],
                         '같은 묶음은 하나')
        self.assertEqual(self.terms('왜 그거 뭐 언제'), [], '불용어만')
        # 10절 검토: '인가'(허가) · '이전'(이관) 은 낱말로 남고, 비인가 · 미인가 · 미인지 는 어미를 떼지 않는다
        words = lambda text: [x[0] for x in self.terms(text)]
        self.assertEqual(words('인가'), ['인가'])
        self.assertEqual(words('인가를'), ['인가'])
        self.assertEqual(words('비인가를 미인가'), ['비인가', '미인가'])
        self.assertEqual(words('비인가 접근 정책'), ['비인가', '접근', '정책'])
        self.assertEqual(words('미인지'), ['미인지'])
        self.assertEqual(words('서버 이전'), ['서버', '이전'])
        self.assertEqual(words('DB 이전을'), ['db', '이전'])
        self.assertEqual(words('이전에 어떻게 했지'), [], "'이전에' 는 불용어")
        self.assertEqual(words('버그인가 배포인지'), ['버그', '배포'], '어미 인가 · 인지 는 두 글자 이상 남으면 뗀다')
        self.assertEqual(words('하는 이야 인지 뭐했지'), [], '어미 한 덩이로만 된 낱말은 버림')
        # 훅 · 명령이 같은 함수를 쓴다
        conn = mc.connect()
        try:
            self.assertEqual([x['term'] for x in mc.query_terms(conn, '지난번 TLS 도커 점검 왜 실패로 떴었지?')],
                             ['tls', '도커', '점검', '실패'])
        finally:
            conn.close()


class C31_SearchStages(unittest.TestCase):
    """31. search 단계 폴백: AND 0건 → OR, OR 0건 → history 포함(+raw), stage 값 정확. 일감 번호 일치가 1위."""

    P = CLI_PATH + '.c31'

    def test_stages(self):
        P = self.P
        w1, w2, w3, w4, nx = tok('kqa'), tok('kqb'), tok('kqc'), tok('kqd'), tok('kqx')
        a = ins_item(P, 'fact', f'C31 {w1} {w2}', tag='c31')
        b = ins_item(P, 'fact', f'C31 {w1} 하나', tag='c31')
        old = ins_item(P, 'decision', f'C31 {w3} 옛 결정', status='superseded', tag='c31')
        raw = ins_item(P, 'raw', 'C31 원문', f'원문 {w3}', tag='c31')
        r = sfind(P, f'{w1} {w2}')
        self.assertEqual([(x[0], x[1]) for x in r], [(a, 1)], 'AND')
        r = sfind(P, f'{w2} {nx}')
        self.assertEqual([(x[0], x[1], x[2]) for x in r], [(a, 2, 1)], 'AND 0건 → OR')
        r = sfind(P, f'{w1} {nx}')
        self.assertEqual({x[0] for x in r}, {a, b})
        self.assertEqual({x[1] for x in r}, {2})
        r = sfind(P, w3)
        self.assertEqual({(x[0], x[1]) for x in r}, {(old, 3), (raw, 3)}, 'OR 0건 → 지난 기록 + raw')
        r = sfind(P, w3, p_kinds=['decision', 'fact'])
        self.assertEqual([(x[0], x[1]) for x in r], [(old, 3)], 'kind 를 주면 단계 3 에도 그 kind 만')
        self.assertEqual(sfind(P, nx), [])
        self.assertEqual(sfind(P, '왜 그거'), [], '낱말이 다 걸러지면 0건(목록 아님)')
        # 일감 번호 일치(issue 칸) > 제목 낱말
        i1 = ins_item(P, 'todo', 'C31 일감 할 일', f'본문 {w4}', issue='#49031', days_ago=20, tag='c31')
        i2 = ins_item(P, 'fact', f'C31 {w4} 메모', '참고 #49031', tag='c31')
        r = sfind(P, f'#49031 {w4}')
        self.assertEqual([x[0] for x in r][:2], [i1, i2])
        self.assertEqual(r[0][1], 1)
        self.assertGreater(r[0][3], r[1][3])
        # 일감 번호 + 다른 낱말, AND 0건 → 단계 2: issue 칸이 null 이고 낱말로만 맞은 행도 hits · score 가 NULL 이
        # 아니고(NULL 이면 desc 에서 맨 위로 온다), 일감 번호가 맞은 항목이 1위
        w5 = tok('kqg')
        j1 = ins_item(P, 'todo', 'C31 일감만 할 일', '본문', issue='#49032', days_ago=30, tag='c31')
        j2 = [ins_item(P, 'fact', f'C31 {w5} 낱말만 {n}', f'본문 {w5}', tag='c31') for n in range(3)]
        r = sfind(P, f'#49032 {w5} 어떻게 됐지')
        self.assertEqual({x[1] for x in r}, {2}, r)
        self.assertTrue(all(x[2] is not None and x[3] is not None for x in r), r)
        self.assertEqual(r[0][0], j1, r)
        self.assertEqual({x[0] for x in r[1:]}, set(j2))
        rc, out, err = memdb('find', '#49032', w5, '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertEqual(ids_of(out)[0], j1, out)
        # CLI find 도 같은 함수: 표시 줄
        rc, out, err = memdb('find', w2, nx, '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[0], '(AND 0건 → OR)')
        self.assertEqual(ids_of(out), [a])
        rc, out, err = memdb('find', w3, '--path', P)
        self.assertEqual(out.splitlines()[0], '(지난 기록에서)', out)
        self.assertEqual(ids_of(out), [old])
        self.assertIn('(raw 에 1건 더 — --raw)', out)
        rc, out, err = memdb('find', '왜', '그거', '--path', P)
        self.assertEqual((rc, out.strip()), (0, '(찾을 낱말 없음 — 불용어 · 한 글자만 있음)'))


class C32_Ask(unittest.TestCase):
    """32. ask: 출력 ≤2000자, 목록 + 본문, 결정은 이유 · 경과 줄 포함. 단계 2–3 은 첫 줄 표시."""

    P = CLI_PATH + '.c32'

    def test_ask(self):
        P = self.P
        w = tok('kqe')
        filler = '\n'.join(f'- C32 긴 본문 줄 {n} ' + '가나다라마바사 ' * 8 for n in range(40))
        d = ins_item(P, 'decision', f'C32 {w} 저장 엔진은 PostgreSQL — 이유: 소켓 전용 · 표 형태 — 정한 사람: 사용자',
                     filler + '\n경과: #1 C32 옛 결정 OpenSearch (2026-12-01) → 바뀜', tag='c32')
        others = [ins_item(P, 'fact', f'C32 {w} 사실 {n}', filler, days_ago=n + 1, tag='c32') for n in range(6)]
        rc, out, err = memdb('ask', f'{w} 엔진 왜 그렇게 정했지', '--path', P)
        self.assertEqual(rc, 0, err)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()[:12]), file=sys.stderr, end='')
        out = out.rstrip('\n')
        self.assertLessEqual(len(out), 2000)
        lines = out.splitlines()
        self.assertEqual(ids_of(out)[0], d, '1위 = 제목에 두 낱말이 맞은 결정')
        self.assertLessEqual(len([x for x in lines if re.match(r'#\d+ ', x)]), 5)
        self.assertIn(f'--- #{d} 본문', out)
        body = out.split(f'--- #{d} 본문', 1)[1]
        self.assertIn('이유: 소켓 전용', body)
        self.assertIn('경과: #1 C32 옛 결정', body, '경과 줄이 긴 본문 뒤에 있어도 먼저')
        self.assertNotIn('(단계', lines[0])
        # 점수가 비슷하면 본문 2건, 그래도 ≤2000
        rc, out, err = memdb('ask', f'{w} 사실', '--path', P)
        out = out.rstrip('\n')
        self.assertLessEqual(len(out), 2000)
        self.assertEqual(len(re.findall(r'^--- #\d+ 본문', out, re.M)), 2, out[-400:])
        # 단계 2 표시
        rc, out, err = memdb('ask', f'{w} 엔진 {tok("kqx")}', '--path', P)
        self.assertTrue(out.startswith('(단계 2: AND 0건 → OR'), out[:80])
        rc, out, err = memdb('ask', '왜 그거', '--path', P)
        self.assertEqual(out.strip(), '(찾을 낱말 없음 — 불용어 · 한 글자만 있음)')
        self.assertTrue(others)
        # 일감 번호 + 낱말, AND 0건(단계 2)에서 issue 가 null 인 행이 섞여도 오류 없이 일감 항목이 1위
        w6 = tok('kqh')
        j1 = ins_item(P, 'todo', 'C32 일감만 할 일', '본문', issue='#49033', days_ago=30, tag='c32')
        [ins_item(P, 'fact', f'C32 {w6} 낱말만 {n}', f'본문 {w6}', tag='c32') for n in range(3)]
        rc, out, err = memdb('ask', f'#49033 {w6} 어떻게 됐지', '--path', P)
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith('(단계 2: AND 0건 → OR'), out[:80])
        self.assertEqual(ids_of(out)[0], j1, out[:300])


class C33_PreInject(unittest.TestCase):
    """33. 선주입: 트리거 있는 입력에만, ≤600자, 같은 id 두 번 안 넣음, 요약 뒤 다시 가능, 트리거 없으면 출력 없음,
    모듈 · 범위 밖 세션 없음, 훅 시간 < 2초."""

    P = HOOK_PATH + '.c33'

    def setUp(self):
        self.w = tok('kqf')
        self.sw = switch_file('inject_c33', self.P + '\n')
        self.items = [ins_item(self.P, k, f'C33 {self.w} 항목 {n} ' + '길게 ' * 30, issue=iss, days_ago=n, tag='c33')
                      for n, (k, iss) in enumerate([('todo', '#47133'), ('decision', None), ('fact', None),
                                                    ('done', None), ('fact', None)])]

    def session(self, path=None):
        sid = new_sid('c33')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user('C33 처음')], mode='w')
        register(sid, path=path or self.P, transcript=tp)
        return sid, tp

    def ups(self, sid, tp, prompt, sw=None):
        rc, out, el = run_hook({'hook_event_name': 'UserPromptSubmit', 'prompt': prompt, 'session_id': sid,
                                'cwd': CWD_PROJ, 'transcript_path': tp}, env={'MEMDB_INJECT_SWITCH': sw or self.sw})
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        return ctx_of(out)

    @staticmethod
    def related(ctx):
        if not ctx or mc.RELATED_HEAD not in ctx:
            return None
        part = ctx.split(mc.RELATED_HEAD, 1)[1]
        return ids_of(part.split('\n\n', 1)[0].lstrip('\n'))

    def test_a_trigger_once_and_after_compact(self):
        sid, tp = self.session()
        w = self.w
        self.assertIsNone(self.ups(sid, tp, f'{w} 보통 입력'), '트리거 없으면 출력 없음')
        c1 = self.ups(sid, tp, f'지난번 {w} 어떻게 됐지?')
        self.assertIsNotNone(c1)
        self.assertTrue(c1.startswith(mc.RELATED_HEAD), c1[:80])
        self.assertLessEqual(len(c1), 600)
        first = self.related(c1)
        self.assertEqual(len(first), 4)
        self.assertTrue(set(first) <= set(self.items))
        print('\n' + '\n'.join('    ' + x for x in c1.splitlines()), file=sys.stderr, end='')
        ev = last_event(sid, 'UserPromptSubmit')
        self.assertIn('선주입 4건', ev[1])
        c2 = self.ups(sid, tp, f'{w} 그때 왜 그렇게 했었지')
        second = self.related(c2)
        self.assertEqual(set(second), set(self.items) - set(first), '같은 id 두 번 안 넣음')
        self.assertIsNone(self.ups(sid, tp, f'지난번 {w} 다시'), '다 넣었으면 출력 없음')
        self.assertEqual(sorted(q('select injected_ids from mem.sessions where session_id = %s', (sid,))[0][0]),
                         sorted(self.items))
        # 요약 뒤에는 다시 넣을 수 있다(상태 주입과 합쳐 한 번에)
        run_hook({'hook_event_name': 'PostCompact', 'trigger': 'auto', 'session_id': sid, 'cwd': CWD_PROJ,
                  'compact_summary': '요약\n## 현재 상태\n- C33 상태\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- 없음\n'})
        self.assertEqual(q('select injected_ids from mem.sessions where session_id = %s', (sid,))[0][0], [])
        c3 = self.ups(sid, tp, f'지난번 {w} 어떻게 됐지?')
        self.assertTrue(c3.startswith(f'[memdb 상태 — {self.P} · '), c3[:60])
        self.assertEqual(self.related(c3), first)
        # transcript 의 compact_boundary 로 안 요약도 비운다
        write_lines(tp, [tl_boundary(utc_now_z()), tl_user('요약 뒤')])
        c4 = self.ups(sid, tp, f'지난번 {w} 어떻게 됐지?')
        self.assertEqual(self.related(c4), first)

    def test_b_issue_topic_skip_scope(self):
        w = self.w
        sid, tp = self.session()
        c = self.ups(sid, tp, '#47133 은 끝났나')
        self.assertEqual(self.related(c)[0], self.items[0], '일감 번호 트리거 · 1위')
        sid, tp = self.session()
        c = self.ups(sid, tp, f'{w} 아키텍처 쪽 정리')               # ws.proj 사전 별칭(arch) — 조상 사전
        self.assertIsNotNone(self.related(c), '토픽 별칭 트리거')
        for prompt in (f'[자동 저장] 지난번 {w}', f'<cross-session-message from="x">지난번 {w}</cross-session-message>',
                       f'[알림 훅 — 시험] 지난번 {w}'):
            sid, tp = self.session()
            self.assertIsNone(self.ups(sid, tp, prompt), prompt[:20])
        sid, tp = self.session()
        self.assertIsNone(self.ups(sid, tp, f'지난번 {w}', sw=switch_file('inject_c33_other', 'ws.proj\n')),
                          '주입 대상 아닌 path(모듈)')
        sid, tp = self.session(path=EXT_PATH)
        self.assertIsNone(self.ups(sid, tp, f'지난번 {w}', sw=switch_file('inject_c33_ext', EXT_PATH + '\n')),
                          '범위 밖이던 path')
        sid, tp = self.session()
        self.assertIsNone(self.ups(sid, tp, f'지난번 {tok("kqx")} 어떻게 됐지'), '맞는 것 없으면 출력 없음')
        self.assertIn('선주입 0건', last_event(sid, 'UserPromptSubmit')[1])
        # 일감 번호 + 낱말, AND 0건(단계 2)에서 issue 가 null 인 행이 섞여도 오류 없이 주입, 일감 항목이 1위
        j1 = ins_item(self.P, 'todo', 'C33 일감만 할 일', '본문', issue='#47135', days_ago=30, tag='c33')
        sid, tp = self.session()
        c = self.ups(sid, tp, f'#47135 {w} 어떻게 됐지')
        self.assertIsNotNone(self.related(c), last_event(sid, 'UserPromptSubmit')[1])
        self.assertEqual(self.related(c)[0], j1)
        self.assertNotIn('오류', last_event(sid, 'UserPromptSubmit')[1])


class C35_Synonyms(unittest.TestCase):
    """35. 같은 말: 「도커」로 docker 항목, 「레디스」로 redis 항목. synonym add 멱등. 「TLS 도커」 → #10003 항목."""

    P = CLI_PATH + '.c35'

    def test_synonyms(self):
        P = self.P
        w = tok('kqg')
        dk = ins_item(P, 'fact', f'C35 {w} Docker 이미지 정리', tag='c35')
        rd = ins_item(P, 'fact', f'C35 {w} redis 캐시 설정', tag='c35')
        pg = ins_item(P, 'fact', f'C35 {w} upgrade 메모', tag='c35')      # pg 는 낱말 경계에서만
        for word, exp in (('도커', [dk]), ('레디스', [rd]), ('DOCKER', [dk])):
            rc, out, err = memdb('find', w, word, '--path', P)
            self.assertEqual(rc, 0, err)
            self.assertEqual(ids_of(out), exp, (word, out))
        self.assertEqual([x[0] for x in sfind(P, '도커')], [dk])
        self.assertEqual([x[0] for x in sfind(P, '레디스')], [rd])
        # 「포스트그레스」 → 같은 말 pg 는 낱말 경계에서만(upgrade 안 맞음). 직접 친 pg 는 부분 일치 그대로
        self.assertEqual(sfind(P, '포스트그레스'), [])
        self.assertEqual([x[0] for x in sfind(P, 'pg')], [pg])
        term = 'memdbtestc35컨테이너'
        n0 = q('select count(*) from mem.synonyms')[0][0]
        rc, out, err = memdb('synonym', 'add', term, '도커')
        self.assertEqual((rc, out.strip()), (0, f'같은 말 {term} → docker 넣음'), err)
        rc, out, err = memdb('synonym', 'add', term, 'docker')
        self.assertEqual(out.strip(), f'같은 말 {term} → docker 이미 있음')
        self.assertEqual(q('select count(*) from mem.synonyms')[0][0], n0 + 1)
        rc, out, err = memdb('find', w, term, '--path', P)
        self.assertEqual(ids_of(out), [dk], '더한 낱말로도 찾힘')
        rc, out, err = memdb('synonym', 'list', '도커')
        self.assertIn(term, out)
        self.assertTrue(out.startswith('docker: '))
        # 「TLS 도커」(retitle 된 제목 · 본문의 도커) --path 상위 5 에 #10003 관련 항목
        RP = P + '.real'
        ins_item(RP, 'history', '2026-09-15 TLS 점검 — TC-03–TC-08 동시 실패 · 현상 [#10003]',
                 '- 도커 컨테이너 로그 설정 누락 (#10003)', tag='c35')
        for n in range(6):
            ins_item(RP, 'fact', f'C35 도커 이미지 정리 {n}', tag='c35')
        rc, out, err = memdb('find', 'TLS', '도커', '--path', RP)
        self.assertEqual(rc, 0, err)
        top = [x for x in out.splitlines() if re.match(r'#\d+ ', x)][:5]
        print('\n' + '\n'.join('    ' + x for x in top), file=sys.stderr, end='')
        self.assertTrue(any('10003' in x for x in top), top)


class C36_StateRefine(unittest.TestCase):
    """36. state: 같은 할 일 두 번 안 나옴, 빈 토픽 머리 없음, 주의 절은 제목에 금지어 있는 fact 만(흔한 낱말 뺌)."""

    P = HOOK_PATH + '.c36'

    def state(self, path, mx=4000):
        rc, out, err = memdb('state', '--path', path, '--max', str(mx))
        self.assertEqual(rc, 0, err)
        return out.rstrip('\n')

    def test_a_once_and_no_empty_head(self):
        P = self.P
        multi = ins_item(P, 'todo', 'C36 여러 토픽 할 일', topics=['zc36b', 'zc36a'], tag='c36')
        for n in range(2):
            ins_item(P, 'todo', f'C36 a 할 일 {n}', topics=['zc36a'], days_ago=1, tag='c36')
            ins_item(P, 'todo', f'C36 b 할 일 {n}', topics=['zc36b'], days_ago=1, tag='c36')
        # 활동 트랙 7개 × 4건 → 표시 상한(20)에 걸려 줄이 0개가 되는 트랙이 생긴다
        for t in range(7):
            for n in range(4):
                ins_item(P, 'todo', f'C36 트랙{t} 할 일 {n}', topics=[f'zc36t{t}'], days_ago=2, tag='c36')
        out = self.state(P)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        self.assertEqual(out.count(f'#{multi} '), 1, '여러 토픽 할 일은 한 번만')
        sec = out.split('## 열린 할 일', 1)[1].split('\n## ', 1)[0]
        lines = sec.splitlines()[1:]
        for i, ln in enumerate(lines):
            if ln.startswith('### '):
                self.assertTrue(i + 1 < len(lines) and lines[i + 1].startswith('- #'), f'빈 토픽 머리: {ln}')
        heads = {h.split(' (', 1)[0] for h in re.findall(r'^### (.+)$', sec, re.M)}
        other = [ln for ln in lines if ln.startswith('그 밖: ')]
        self.assertEqual(len(other), 1, sec)
        moved = {f'zc36t{t}' for t in range(7)} - heads
        self.assertTrue(moved, '표시 상한에 걸린 트랙이 있어야(시험 전제)')
        for t in moved:
            self.assertIn(f'{t} 4', other[0])
        self.assertEqual(len(ids_of(re.sub(r'^- ', '', sec, flags=re.M))),
                         len(set(ids_of(re.sub(r'^- ', '', sec, flags=re.M)))), '같은 할 일 두 번')

    def test_b_caution_title_only(self):
        P = self.P + 'c'
        ins_item(P, 'todo', 'C36 배포 스크립트 롤백 순서 정리', tag='c36')
        ins_item(P, 'todo', 'C36 서버 설정 파일 작업 확인', tag='c36')
        yes = ins_item(P, 'fact', 'C36 배포 스크립트 롤백 금지 사항', tag='c36')
        body_only = ins_item(P, 'fact', 'C36 배포 스크립트 롤백 메모', '운영 중 롤백 금지 · 지우면 안 됨', tag='c36')
        common = ins_item(P, 'fact', 'C36 서버 설정 파일 작업 주의', tag='c36')
        keep = ins_item(P, 'fact', 'C36 배포 스크립트 롤백 기록 보존', tag='c36')
        out = self.state(P)
        cau = out.split('## 주의', 1)[1].split('\n## ', 1)[0] if '## 주의' in out else ''
        got = set(ids_of(re.sub(r'^- ', '', cau, flags=re.M)))
        self.assertEqual(got, {yes, keep}, out)
        self.assertNotIn(body_only, got)
        self.assertNotIn(common, got, '흔한 낱말(서버 설정 파일 작업)만 겹치면 아님')


# ================================================================ 11절 확대 준비 37–39

MD37 = ['# C37 시험 요약',                    # 1  (본문 없음 — 가져오기가 뺌)
        '',                                  # 2
        '## 🎯 **현재 상태**',                 # 3  (본문 없음 — 가져오기가 뺌)
        '',                                  # 4
        '### 진행 중 C37가',                   # 5  ← 파일 맨 위 절(날짜 없음)
        '- C37 줄 가',                         # 6
        '### 최근 C37나 (2026-12-01)',         # 7
        '- C37 줄 나',                         # 8
        '### 완료 C37다',                      # 9
        '- C37 줄 다',                         # 10
        '## 📋 **산출물 C37라**',              # 11 ← 같은 단계(##) 제목 — 여기서 끝
        '- C37 줄 라',                         # 12
        '## 2026-12-10 추가: C37마 작업',      # 13 ← 날짜 있는 최신 context(가져오기 규칙)
        '- C37 줄 마']                         # 14


def ins37(path, kind, title, body, source, happened=None, tag='c37'):
    """happened_on 을 null 로도 넣을 수 있는 시험 항목 넣기(가져오기와 같은 꼴)."""
    return q("""insert into mem.items(path, kind, status, title, body, source, happened_on, hash)
                values (%s::ltree, %s, 'active', %s, %s, %s, %s, %s) returning id""",
             (path, kind, title, body, source, happened, f'memdbtest-{tag}-' + uuid.uuid4().hex))[0][0]


def state_of(path, mx=4000):
    rc, out, err = memdb('state', '--path', path, '--max', str(mx))
    assert rc == 0, err
    return out.rstrip('\n')


def now_block(out):
    """「## 지금 상태」 절(머리 줄 포함) — 다음 ## 절 또는 꼬리 앞까지."""
    s = out.split('## 지금 상태', 1)[1]
    s = re.split(r'\n## |\n더 찾기: ', s, maxsplit=1)[0]
    return '## 지금 상태' + s


class C37_SummaryOnlyState(unittest.TestCase):
    """37. 할 일 · 결정 · 사실 0건 경로의 state 가 SUMMARY 최신 절과 그 소절을 담음(≤2500자), 날짜 없는 맨 위 절 우선."""

    P = HOOK_PATH + '.c37'

    def make(self, path, bodies=None, fname='SESSION_SUMMARY.md', write=True):
        d = tempfile.mkdtemp(prefix='c37-', dir=SCR)
        fp = os.path.join(d, fname)
        if write:
            with open(fp, 'w', encoding='utf-8') as f:
                f.write('\n'.join(MD37) + '\n')
        b = bodies or {}
        ids = {}
        ids[5] = ins37(path, 'summary', '진행 중 C37가', b.get(5, '- C37 줄 가'), f'{fp}:5')
        ids[7] = ins37(path, 'summary', '최근 C37나 (2026-12-01)', b.get(7, '- C37 줄 나'), f'{fp}:7',
                       dt.date(2026, 12, 1))
        ids[9] = ins37(path, 'summary', '완료 C37다', b.get(9, '- C37 줄 다'), f'{fp}:9')
        ids[11] = ins37(path, 'summary', '📋 산출물 C37라', '- C37 줄 라', f'{fp}:11')
        ids[13] = ins37(path, 'context', '2026-12-10 추가: C37마 작업', '- C37 줄 마', f'{fp}:13',
                        dt.date(2026, 12, 10))
        return fp, ids

    def test_a_top_section_and_subsections(self):
        P = self.P
        fp, ids = self.make(P)
        # 옛 가져오기에서 남은 행: 같은 줄의 다른 제목(파일과 안 맞음) · 제목 줄이 아닌 줄 — 둘 다 쓰지 않는다
        stale5 = ins37(P, 'summary', '옛 제목 C37', '- C37 옛 줄 1', f'{fp}:5')
        stale8 = ins37(P, 'summary', 'C37 옛 절', '- C37 옛 줄 2', f'{fp}:8')
        out = state_of(P)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        blk = now_block(out)
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[5]} -----) 진행 중 C37가'), blk[:80])
        for s in ('C37 줄 가', f'### 최근 C37나 (2026-12-01) (#{ids[7]})', 'C37 줄 나', f'### 완료 C37다 (#{ids[9]})',
                  'C37 줄 다'):
            self.assertIn(s, blk)
        self.assertLess(blk.index('C37 줄 가'), blk.index('C37 줄 나'))
        self.assertLess(blk.index('C37 줄 나'), blk.index('C37 줄 다'))
        for s in ('C37 줄 라', 'C37 줄 마', 'C37 옛 줄'):
            self.assertNotIn(s, out)
        self.assertNotIn(f'#{stale5}', out)
        self.assertNotIn(f'#{stale8}', out)
        self.assertIn(f'\n그 앞: #{ids[13]} 12-10 2026-12-10 추가: C37마 작업', blk)
        self.assertLessEqual(len(blk), 2500 + 200)            # 본문 ≤2500 + 머리 줄
        self.assertEqual(out.splitlines()[-1], mc.state_footer(P))

    def test_b_long_cut(self):
        P = self.P + 'b'
        long = '\n'.join(f'- C37 긴 줄 {n:03d} ' + '가나다라마 ' * 8 for n in range(60))
        fp, ids = self.make(P, bodies={7: long, 9: long})
        out = state_of(P)
        blk = now_block(out)
        body = blk.split('\n', 1)[1]
        self.assertLessEqual(len(body), 2500, len(body))
        self.assertIn(f'… memdb show {ids[7]} (소절 1개 더)', body)
        self.assertIn('C37 줄 가', body)
        self.assertIn(f'그 앞: #{ids[13]} ', body)
        self.assertLessEqual(len(out), 4000)

    def test_c_not_bare_or_no_file(self):
        # 사실이 하나라도 있으면 예전처럼(최신 context 하나)
        P = self.P + 'c'
        fp, ids = self.make(P)
        ins_item(P, 'fact', 'C37 고정 사실', tag='c37')
        out = state_of(P)
        self.assertIn(f'## 지금 상태 (#{ids[13]} 12-10)', out)
        self.assertNotIn('### 최근 C37나', out)
        # 원본 파일을 못 읽으면 소절 없이 맨 위 절만
        P = self.P + 'd'
        fp, ids = self.make(P, write=False)
        out = state_of(P)
        blk = now_block(out)
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[5]} '), blk[:60])
        self.assertNotIn('C37 줄 나', blk)
        self.assertIn(f'그 앞: #{ids[13]} ', blk)
        # wrap 이 넣은 context(파일 출처 아님)가 최신이면 그것이 지금 상태(더 새것)
        P = self.P + 'e'
        fp, ids = self.make(P)
        w = ins37(P, 'context', 'C37 wrap 상태', '- C37 wrap 줄', 'wrap:memdbtest')
        out = state_of(P)
        self.assertIn(f'## 지금 상태 (#{w} ', out)
        self.assertNotIn('C37 줄 가', out)

    def md_items(self, path, md, write=True):
        """md 를 SESSION_SUMMARY.md 로 쓰고 가져오기와 같은 규칙(parse_md · 최신 날짜 절 = context, 날짜 없으면 첫
        제목 절)으로 항목을 넣는다. 반환 (파일, {줄: id})."""
        d = tempfile.mkdtemp(prefix='c37x-', dir=SCR)
        fp = os.path.join(d, 'SESSION_SUMMARY.md')
        text = '\n'.join(md) + '\n'
        if write:
            with open(fp, 'w', encoding='utf-8') as f:
                f.write(text)
        chunks = mc.parse_md(text, 2026)
        best, ci = None, None
        for i, ch in enumerate(chunks):
            if ch['date'] and (best is None or ch['date'] > best):
                best, ci = ch['date'], i
        if ci is None:
            ci = next((i for i, ch in enumerate(chunks) if ch['title']), 0)
        ids = {}
        for i, ch in enumerate(chunks):
            ids[ch['line']] = ins37(path, 'context' if i == ci else 'summary', mc._clean_head(ch['title'] or 'SESSION_SUMMARY'),
                                    ch['body'], f'{fp}:{ch["line"]}', ch['date'])
        return fp, ids

    def test_e_dated_log_not_widened(self):
        """결함 (a): 본문 빈 ## 아래 날짜별 ### 절 — 기준 절(12-17)만, 다른 날 절은 붙이지 않는다."""
        P = self.P + 'f'
        fp, ids = self.md_items(P, ['# C37f 요약', '', '## 작업 기록', '',
                                    '### 2026-12-17 C37f 오늘', '- C37f 줄 17',
                                    '### 2026-12-16 C37f 어제', '- C37f 줄 16',
                                    '### 2026-12-15 C37f 그제', '- C37f 줄 15'])
        out = state_of(P)
        blk = now_block(out)
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[5]} 12-17) 2026-12-17 C37f 오늘'), blk[:80])
        self.assertIn('C37f 줄 17', blk)
        for s in ('C37f 줄 16', 'C37f 줄 15', '그 앞:'):
            self.assertNotIn(s, out)

    def test_f_preamble_not_anchor(self):
        """결함 (b): 첫 제목 앞 머리말(줄 1)은 기준 절이 아니다 — 파일 전체를 붙이지 않는다. 원본을 못 읽어도 같다."""
        md = ['> C37g 머리말 — 이 파일은 저장본', '', '## C37g 현재 상태', '- C37g 줄 현재',
              '### C37g 소절', '- C37g 줄 소절', '## 2026-12-10 C37g 기록', '- C37g 줄 기록',
              '## 2026-12-09 C37g 옛 기록', '- C37g 줄 옛']
        for P, write in ((self.P + 'g', True), (self.P + 'h', False)):
            fp, ids = self.md_items(P, md, write=write)
            self.assertIn(1, ids)                          # 머리말도 항목으로 들어가 있다(가져오기와 같게)
            out = state_of(P)
            blk = now_block(out)
            self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[3]} '), (write, blk[:80]))
            self.assertIn('C37g 줄 현재', blk)
            if write:
                self.assertIn(f'### C37g 소절 (#{ids[5]})', blk)
            for s in ('C37g 머리말', 'C37g 줄 기록', 'C37g 줄 옛', 'SESSION_SUMMARY'):
                self.assertNotIn(s, blk)
            self.assertIn(f'그 앞: #{ids[7]} 12-10 ', blk)

    def test_g_single_h1_not_anchor(self):
        """결함 (c): 파일에 하나뿐인 # 제목(문서 제목)에 본문이 있어도 기준 절은 그 아래 첫 절."""
        P = self.P + 'i'
        fp, ids = self.md_items(P, ['# C37i 요약', '- C37i 머리 본문', '## C37i 진행 중', '- C37i 줄 진행',
                                    '## 2026-12-12 C37i 기록', '- C37i 줄 기록'])
        out = state_of(P)
        blk = now_block(out)
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[3]} '), blk[:80])
        self.assertIn('C37i 줄 진행', blk)
        for s in ('C37i 머리 본문', 'C37i 줄 기록'):
            self.assertNotIn(s, blk)
        # # 제목이 여럿이면 # 도 절이다(다음 # 전까지, 날짜는 한 가지까지)
        P = self.P + 'j'
        fp, ids = self.md_items(P, ['# C37j 현재', '- C37j 줄 현재', '## C37j 메모', '- C37j 줄 메모',
                                    '## 2026-12-12 C37j 기록', '- C37j 줄 12', '## 2026-12-11 C37j 기록', '- C37j 줄 11',
                                    '# C37j 옛 절', '- C37j 줄 옛'])
        blk = now_block(state_of(P))
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[1]} '), blk[:80])
        for s in ('C37j 줄 현재', 'C37j 줄 메모', 'C37j 줄 12'):
            self.assertIn(s, blk)
        for s in ('C37j 줄 11', 'C37j 줄 옛'):
            self.assertNotIn(s, blk)

    def test_h_widened_one_date_only(self):
        """본문 빈 ## 현재 상태 아래 날짜 없는 첫 소절: 형제 소절은 붙이되 날짜는 한 가지까지(둘째 날짜 절 앞에서 끊음)."""
        P = self.P + 'k'
        fp, ids = self.md_items(P, ['# C37k 요약', '', '## 현재 상태', '', '### C37k 진행 중', '- C37k 줄 진행',
                                    '### C37k 최근 (2026-12-14)', '- C37k 줄 14', '### C37k 메모', '- C37k 줄 메모',
                                    '### C37k 지난 (2026-12-13)', '- C37k 줄 13', '## C37k 산출물', '- C37k 줄 산출'])
        out = state_of(P)
        blk = now_block(out)
        self.assertTrue(blk.startswith(f'## 지금 상태 (#{ids[5]} '), blk[:80])
        for s in ('C37k 줄 진행', f'### C37k 최근 (2026-12-14) (#{ids[7]})', 'C37k 줄 14', 'C37k 줄 메모'):
            self.assertIn(s, blk)
        for s in ('C37k 줄 13', 'C37k 줄 산출', '그 앞:'):
            self.assertNotIn(s, blk)

    def test_d_imported_team(self):
        """가져오기(import)만 한 경로(할 일 0건 — 예: team): state 가 파일 맨 위 절 + 소절(≤2500자)."""
        d = os.path.join(WSD, 'team37', 'claude-sessions')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'SESSION_SUMMARY.md'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(MD37) + '\n')
        conn = mc.connect()
        try:
            st = mc.import_dirs(conn, [d])
        finally:
            conn.close()
        self.assertGreater(st['new'], 0)
        P = 'ws.team37'
        n = q("""select count(*) from mem.items where path = %s
                 and ((kind in ('decision', 'fact') and status = 'active') or (kind = 'todo' and status = 'open'))""",
              (P,))[0][0]
        self.assertEqual(n, 0, '전제: 할 일 · 결정 · 사실 0건')
        out = state_of(P)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()[:12]), file=sys.stderr, end='')
        self.assertLessEqual(len(out), 4000)
        m = re.search(r'^## 지금 상태 \(#(\d+) ', out, re.M)
        self.assertTrue(m, out[:200])
        src = q('select source from mem.items where id = %s', (int(m.group(1)),))[0][0]
        fp, ln = mc.source_file(src)
        self.assertTrue(fp.endswith('/team37/claude-sessions/SESSION_SUMMARY.md'), src)
        lines = [mc.source_file(s_)[1] for (s_,) in q("""select source from mem.items where path = %s
                     and status = 'active' and kind in ('context', 'summary') and source like %s""", (P, fp + ':%'))]
        self.assertEqual(ln, min(lines), '파일 맨 위 절')
        self.assertIn('C37 줄 가', out)
        self.assertIn('C37 줄 나', out)
        self.assertLessEqual(len(now_block(out).split('\n', 1)[1]), 2500)


class C38_RecentTodos(unittest.TestCase):
    """38. 트랙 없는 최근 할 일이 「### 최근」에 나오고 같은 항목이 두 번 안 나옴. 트랙 없음 묶음도 줄을 냄."""

    P = HOOK_PATH + '.c38'

    def test_a_recent_first(self):
        P = self.P
        for t in range(6):                       # 활동 트랙 6개 × 4건(3일 전) → 표시 상한 20 에 걸림
            for n in range(4):
                ins_item(P, 'todo', f'C38 트랙{t} 할 일 {n}', topics=[f'zc38t{t}'], days_ago=3, tag='c38')
        new_none = [ins_item(P, 'todo', f'C38 트랙 없는 최근 할 일 {n}', days_ago=1, tag='c38') for n in range(2)]
        old_none = [ins_item(P, 'todo', f'C38 트랙 없는 옛 할 일 {n}', days_ago=20, tag='c38') for n in range(3)]
        out = state_of(P)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        sec = out.split('## 열린 할 일', 1)[1].split('\n## ', 1)[0].split('\n더 찾기: ', 1)[0]
        heads = re.findall(r'^### (.+)$', sec, re.M)
        self.assertEqual(heads[0], '최근 (7일 안 열림 26)', heads)
        rec = sec.split('### 최근', 1)[1].split('\n###', 1)[0]
        rids = ids_of(re.sub(r'^- ', '', rec, flags=re.M))
        self.assertEqual(len(rids), 5)
        self.assertEqual(rids[:2], sorted(new_none, reverse=True), '트랙 없는 최근 할 일이 「최근」 맨 앞')
        allids = ids_of(re.sub(r'^- ', '', sec, flags=re.M))
        self.assertEqual(len(allids), len(set(allids)), '같은 할 일 두 번')
        self.assertLessEqual(len(allids), mc.TODO_SHOW)
        # 트랙 없음 묶음: 다른 트랙처럼 활동 순서(최근 할 일이 있어 맨 앞쪽) — 옛 할 일 3건이 줄로 나옴
        self.assertIn('(트랙 없음) (열림 5)', heads)
        g = sec.split('### (트랙 없음) (열림 5)', 1)[1].split('\n###', 1)[0].split('\n그 밖', 1)[0]
        self.assertEqual(ids_of(re.sub(r'^- ', '', g, flags=re.M)), sorted(old_none, reverse=True))
        # 상한에 걸린 트랙은 「그 밖」 줄로(빈 머리 없음)
        lines = sec.splitlines()
        for i, ln in enumerate(lines):
            if ln.startswith('### '):
                self.assertTrue(i + 1 < len(lines) and lines[i + 1].startswith('- #'), f'빈 머리: {ln}')
        self.assertEqual(len([x for x in lines if x.startswith('그 밖: ')]), 1, sec)

    def test_b_old_due_stays_top(self):
        """9절 4 와 함께: 7일보다 오래된 할 일이라도 기한이 있으면 그 묶음이 「최근」보다 위."""
        P = self.P + 'b'
        due = dt.date.today() + dt.timedelta(days=3)
        old_due = ins_item(P, 'todo', f'C38 오래된 기한 할 일 기한 {due:%m-%d}', topics=['zc38d'], days_ago=10,
                           tag='c38')
        new = [ins_item(P, 'todo', f'C38 새 할 일 {n}', days_ago=0, tag='c38') for n in range(2)]
        out = state_of(P)
        sec = out.split('## 열린 할 일', 1)[1]
        heads = re.findall(r'^### (.+)$', sec, re.M)
        self.assertEqual(heads[:2], ['zc38d (열림 1)', '최근 (7일 안 열림 2)'], heads)
        items = ids_of(re.sub(r'^- ', '', sec.split('\n## ', 1)[0], flags=re.M))
        self.assertEqual(items[0], old_due)
        self.assertEqual(sorted(items[1:3]), sorted(new))


TEAM_DIR = os.path.join(WSD, 'team')
TEAM_MOD = os.path.join(WSD, 'team', 'manager', 'svc-ctrl')
LAB_DIR = os.path.join(WSD, 'lab')


class C39_MemdbRoots(unittest.TestCase):
    """39. memdb_roots: `<ws>/team/**` 한 줄로 team 루트 · 모듈 세션 모두 기록 · 주입 대상, lab 은 아님.
    파일이 없거나 비었거나 주석뿐이면 아무 세션도 대상이 아니다."""

    @classmethod
    def setUpClass(cls):
        for d in (TEAM_DIR, TEAM_MOD, LAB_DIR):
            os.makedirs(d, exist_ok=True)
        cls.roots = switch_file('memdb_roots_team', f'# 시험 — team 만\n\n  {WSD}/team/**   # team 루트 + 모듈\n'
                                                    f'#{WSD}/lab\n')

    def hook_start(self, pd, roots, inject=None):
        sid = new_sid('c39')
        env = {'MEMDB_ROOTS_FILE': roots, 'CLAUDE_PROJECT_DIR': pd}
        if inject:
            env['MEMDB_INJECT_SWITCH'] = inject
        rc, out, el = run_hook({'hook_event_name': 'SessionStart', 'source': 'startup', 'session_id': sid,
                                'cwd': pd}, env=env)
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        row = q('select path::text, last_inject_at from mem.sessions where session_id = %s', (sid,))
        return out, (row[0] if row else None), last_event(sid, 'SessionStart')

    def test_a_hook(self):
        for p in ('ws.team', 'ws.team.manager.svc-ctrl', 'ws.proj'):
            q("""insert into mem.items(path, kind, status, title, hash) values (%s::ltree, 'todo', 'open', %s, %s)
                 on conflict (hash) do nothing""", (p, f'C39 {p} 할 일', f'memdbtest-c39-{p}'))
        for pd, exp_path in ((TEAM_DIR, 'ws.team'), (TEAM_MOD, 'ws.team.manager.svc-ctrl')):
            out, row, ev = self.hook_start(pd, self.roots)
            self.assertIsNotNone(row, f'{pd}: 기록 안 됨 · {ev}')
            self.assertEqual(row[0], exp_path)
            c = ctx_of(out)
            self.assertIsNotNone(c, f'{pd}: 주입 없음 · {ev}')
            self.assertTrue(c.startswith(f'[memdb 상태 — {exp_path} · '), c[:60])
            self.assertLessEqual(len(c), 4000)
            self.assertIsNotNone(row[1], 'last_inject_at')
        # lab 은 아님 — 기록도 주입도 없음
        out, row, ev = self.hook_start(LAB_DIR, self.roots)
        self.assertEqual(out, '')
        self.assertIsNone(row)
        self.assertIn('범위 밖 ws.lab', ev[1])
        # 파일이 없으면 아무 세션도 대상이 아니다
        for pd in (TEAM_DIR, os.path.join(WSD, 'proj'), WSD):
            out, row, ev = self.hook_start(pd, NO_ROOTS)
            self.assertEqual(out, '', pd)
            self.assertIsNone(row, pd)
        # 줄을 더하면(team + proj) 둘 다
        sw = switch_file('inject_proj39', 'ws.proj\n')
        out, row, ev = self.hook_start(os.path.join(WSD, 'proj'), self.roots, inject=sw)
        self.assertTrue((ctx_of(out) or '').startswith('[memdb 상태 — ws.proj · '), ev)
        # 빈 파일 · 주석뿐인 파일은 없는 것과 같다
        for f in (switch_file('roots_empty', ''), switch_file('roots_comments', f'# {WSD}/team/**\n')):
            out, row, ev = self.hook_start(TEAM_DIR, f)
            self.assertIsNone(row, f)

    def test_e_symlink(self):
        """링크로 된 폴더: 글자 그대로 · 링크를 푼 것 둘 다로 판정.
        ① 연 폴더가 링크(<root>/x → <real>/x) ② 줄 자체가 링크(<lnroot> → <real2>)이고 세션은 푼 경로에서 엶."""
        base = tempfile.mkdtemp(prefix='c39ln-', dir=SCR)
        root = os.path.join(base, 'root')
        real = os.path.join(base, 'real', 'x')
        real2 = os.path.join(base, 'real2')
        os.makedirs(root)
        os.makedirs(real)
        os.makedirs(os.path.join(real2, 'y'))
        link = os.path.join(root, 'x')
        os.symlink(real, link)
        lnroot = os.path.join(base, 'lnroot')
        os.symlink(real2, lnroot)
        roots = switch_file('roots_symlink', f'{root}/**\n{lnroot}/**\n')
        cases = ((link, mc.dir_to_ltree(real)), (os.path.join(real2, 'y'), mc.dir_to_ltree(os.path.join(real2, 'y'))))
        for pd, exp in cases:
            out, row, ev = self.hook_start(pd, roots)
            self.assertIsNotNone(row, f'{pd}: 기록 안 됨 · {ev}')
            self.assertEqual(row[0], exp)
            self.assertNotIn('주입 대상 아님', ev[1], pd)
            # 파일이 없으면 범위 밖
            out, row, ev = self.hook_start(pd, NO_ROOTS)
            self.assertIsNone(row, pd)
        # 줄 밖 형제 폴더(base/real 자체, 링크 아님)는 대상 아님
        other = os.path.join(base, 'real')
        out, row, ev = self.hook_start(other, roots)
        self.assertIsNone(row)
        # memdb roots 는 링크 줄에 푼 ltree 도 보인다
        rc, out, err = memdb('roots', env={'MEMDB_ROOTS_FILE': roots})
        self.assertEqual(rc, 0, err)
        self.assertIn(f'{mc.root_ltree(lnroot)} · {mc.dir_to_ltree(real2)} 아래 전부', out)

    def test_d_roots_command(self):
        rc, out, err = memdb('roots', env={'MEMDB_ROOTS_FILE': self.roots})
        self.assertEqual(rc, 0, err)
        print('\n' + '\n'.join('    ' + x for x in out.splitlines()), file=sys.stderr, end='')
        m = re.search(re.escape(WSD) + r'/team/\*\*  → ws\.team 아래 전부 · path (\d+) · 세션 (\d+)', out)
        self.assertTrue(m, out)
        n_path = q("select count(distinct path) from mem.items where path <@ 'ws.team'")[0][0]
        self.assertEqual(int(m.group(1)), n_path)
        self.assertTrue(out.startswith(self.roots + ': 1줄'), out)
        self.assertEqual(out.splitlines()[-1], '주입: 끔(MEMDB_INJECT=0 — 기록만)')
        rc, out, err = memdb('roots', env={'MEMDB_ROOTS_FILE': NO_ROOTS, 'MEMDB_INJECT': '1'})
        self.assertEqual(rc, 0, err)
        self.assertIn('없음', out.splitlines()[0])
        self.assertEqual(out.splitlines()[-1], '주입: 켬')
        for ln in out.splitlines():
            self.assertLessEqual(len(ln), 200)


# ================================================================ 12절 1–4 (판정 기준 41–46, 47 = 이 파일 전체)

SECRETS = {   # 종류 → (글, 원문 비밀값 — DB · 로그에 남으면 안 됨)
    'password': ('DB 접속 password=Hx9pQ2wL7 으로 한다', 'Hx9pQ2wL7'),
    'passwd': ('설정 passwd: Zq81mmK2v 확인', 'Zq81mmK2v'),
    'pwd': ('pwd=Kk2aa91Qq', 'Kk2aa91Qq'),
    'secret': ('secret=Sg7Hd8Js9', 'Sg7Hd8Js9'),
    'token': ('token=Tk1Tk2Tk3Tk4', 'Tk1Tk2Tk3Tk4'),
    'api_key': ('api_key=Ak4Ak5Ak6Ak7', 'Ak4Ak5Ak6Ak7'),
    '비밀번호': ('운영 비밀번호: Bm7Bm8Bm9', 'Bm7Bm8Bm9'),
    '패스워드': ('패스워드=Pw3Pw4Pw5', 'Pw3Pw4Pw5'),
    '암호': ('암호: Ah1Ah2Ah3', 'Ah1Ah2Ah3'),
    'dsn': ("psql 'host=/run dbname=x password=Dsn9Dsn8 user=y'", 'Dsn9Dsn8'),
    'url': ('clone https://bob:UrlPw77x' + '@git.example.com/r.git', 'UrlPw77x'),   # 메일 꼴 검사(test_scrub)에 안 걸리게 이어 붙임
    'bearer': ('curl -H "Authorization: Bearer Br0Br1Br2Br3Br4Br5"', 'Br0Br1Br2Br3Br4Br5'),
    'anthropic': ('키 sk-ant-api03-AbCdEfGhIjKlMnOpQr 넣음', 'sk-ant-api03-AbCdEfGhIjKlMnOpQr'),
    'openai': ('sk-proj-AbCdEfGhIjKlMnOpQrStUv', 'sk-proj-AbCdEfGhIjKlMnOpQrStUv'),
    'github': ('ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123', 'ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123'),
    'github_pat': ('github_pat_11AbCdEfGhIjKlMnOpQrSt_uv', 'github_pat_11AbCdEfGhIjKlMnOpQrSt_uv'),
    'slack': ('xoxb-12345678901-AbCdEf', 'xoxb-12345678901-AbCdEf'),
    'aws': ('AKIAIOSFODNN7EXAMPLX', 'AKIAIOSFODNN7EXAMPLX'),
    'google': ('AIzaSyA-AbCdEfGhIjKlMnOpQrStUvWxYz12345', 'AIzaSyA-AbCdEfGhIjKlMnOpQrStUvWxYz12345'),
    'jwt': ('tok eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9 끝',
            'dozjgNryP4J3jVmNHl0w5N_XgL0n3I9'),
    'pem': ('-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAPemSecretLine\n-----END RSA PRIVATE KEY-----',
            'MIIEpAIBAAKCAQEAPemSecretLine'),
}
NOT_SECRET = ['일감 #10001 처리', 'commit 3f2c1a9e8b7d6c5b4a3f2e1d0c9b8a7f6e5d4c3b', 'uuid 123e4567-e89b-12d3-a456-426614174000',
              '판 1.1.0-r2 배포', 'password 라는 낱말만 있는 문장', '암호화 방식: AES', '`<private>` 태그를 설명하는 글',
              'password=<비밀번호> 꼴로 적는다', 'max_tokens=4000']


P41H, P41C = HOOK_PATH + '.c41', CLI_PATH + '.c41'   # 12절 시험은 하위 path 를 쓴다(앞 시험이 보는 HOOK_PATH ·
P42 = CLI_PATH + '.c42'                               # CLI_PATH 자체를 어지럽히지 않게 — 정리는 cleanup 이 <@ 로)
P43 = HOOK_PATH + '.c43'
P44, P44H = CLI_PATH + '.c44', HOOK_PATH + '.c44p'
P45H, P45C = HOOK_PATH + '.c45', CLI_PATH + '.c45'
P46 = HOOK_PATH + '.c46'


def secret_hits_in_db(values):
    """DB(items · notes · inbox · tasks · hook_events · meta)에 원문 비밀값이 남은 곳."""
    out = []
    for v in values:
        for t, cols in (('items', ('title', 'body')), ('notes', ('title', 'body')), ('inbox', ('body',)),
                        ('tasks', ('title', 'body', 'result')), ('hook_events', ('note',)), ('meta', ('value',))):
            cond = ' or '.join(f"position(%s in coalesce({c}, '')) > 0" for c in cols)
            n = q(f'select count(*) from mem.{t} where {cond}', (v,) * len(cols))[0][0]
            if n:
                out.append((t, v[:6] + '…', n))
    return out


class C41_Redact(unittest.TestCase):
    """41. redact: 각 패턴 · <private> 여러 줄 · 닫힘 없음 · 오탐 금지 · 거는 곳 전부에서 DB 원문 비밀값 0."""

    def test_a_patterns(self):
        for k, (text, val) in SECRETS.items():
            t, h = mc.redact(text)
            self.assertNotIn(val, t, k)
            self.assertIn('[가림:', t, k)
            self.assertTrue(h, k)
            self.assertEqual(mc.redact(t), (t, {}), f'{k} 멱등')
        t, h = mc.redact('앞 <private>첫 줄\n둘째 줄 비밀</private> 뒤')
        self.assertEqual(t, '앞 [private 생략] 뒤')
        self.assertEqual(h, {'private': 1})
        t, _ = mc.redact('앞 <PRIVATE>닫힘 없음\n끝까지 비밀')
        self.assertEqual(t, '앞 [private 생략]')
        t, _ = mc.redact('<private>a</private> 가운데 <private>b</private>')
        self.assertEqual(t, '[private 생략] 가운데 [private 생략]')
        for s in NOT_SECRET:
            self.assertEqual(mc.redact(s), (s, {}), f'오탐: {s}')
        self.assertEqual(mc.redact(None), (None, {}))

    def test_b_write_points(self):
        vals = [v for _t, v in SECRETS.values()] + ['PrivBody77', 'PrivNoClose88']
        allsec = '\n'.join(t for t, _v in SECRETS.values())
        human = allsec + '\n<private>숨김 PrivBody77\n여러 줄</private>\n남는 글'
        sid = new_sid('c41')
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, [tl_user(human), tl_user('마지막 <private>PrivNoClose88 닫지 않음'),
                         tl_tool('Bash', {'command': 'curl -u x -H "Authorization: Bearer Br0Br1Br2Br3Br4Br5" u'}),
                         tl_tool('Edit', {'file_path': '/tmp/x?token=Tk1Tk2Tk3Tk4'})], mode='w')
        register(sid, path=P41H, transcript=tp)
        base = {'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp}
        rc, _o, _e = run_hook({**base, 'hook_event_name': 'Stop'})          # 원문 추출(Stop)
        self.assertEqual(rc, 0)
        raws = q("select title, body from mem.items where session_id = %s and kind = 'raw'", (sid,))
        self.assertGreaterEqual(len(raws), 3, raws)
        self.assertTrue(any('[private 생략]' in (r[1] or '') for r in raws))
        self.assertTrue(any('남는 글' in (r[1] or '') for r in raws), '<private> 밖 글은 남는다')
        # PostCompact 요약문
        summ = FOUR.format(ctx='C41 상태 ' + SECRETS['token'][0], dec='C41 결정 ' + SECRETS['password'][0],
                           todo1='C41 할 일 ' + SECRETS['github'][0], todo2='C41 둘 <private>PrivBody77</private>',
                           done='C41 끝 ' + SECRETS['url'][0]) + '\n본문 ' + allsec
        rc, _o, _e = run_hook({**base, 'hook_event_name': 'PostCompact', 'trigger': 'auto', 'compact_summary': summ})
        self.assertEqual(rc, 0)
        self.assertTrue(last_event(sid, 'PostCompact')[0])
        # wrap · add · note · inbox · task
        rc, out, err = memdb('wrap', '--path', P41C, stdin=summ.replace('C41', 'C41w'))
        self.assertEqual(rc, 0, err)
        rc, out, err = memdb('add', '--kind', 'fact', '--path', P41C, '--title', 'C41 add ' + SECRETS['aws'][0],
                             '--body', allsec)
        self.assertEqual(rc, 0, err)
        rc, out, err = memdb('add', '--batch', '-', '--path', P41C,
                             stdin=json.dumps({'kind': 'todo', 'title': 'C41 batch ' + SECRETS['slack'][0],
                                               'body': SECRETS['jwt'][0]}, ensure_ascii=False))
        self.assertEqual(rc, 0, err)
        rc, out, err = memdb('note', 'put', '--title', 'C41 노트 ' + SECRETS['secret'][0], '--path', P41C,
                             stdin=allsec)
        self.assertEqual(rc, 0, err)
        rc, out, err = memdb('inbox', 'put', '--to', P41C, '--body', 'C41 알림 ' + SECRETS['anthropic'][0])
        self.assertEqual(rc, 0, err)
        rc, out, err = memdb('task', 'send', '--to', P41C, '--title', 'C41 일 ' + SECRETS['pwd'][0],
                             '--body', allsec, env={'MEMDB_PATH': P41C})   # 보낸 path(=본문 note path)도 시험 path — 실 path 'ws' 에 노트를 남기지 않게
        self.assertEqual(rc, 0, err)
        tid = mc.parse_id(out.strip())
        rc, out, err = memdb('task', 'set', str(tid), 'done', '--result', SECRETS['openai'][0])
        self.assertEqual(rc, 0, err)
        # 훅 오류 로그 · hook_events.note · meta last_error
        hm = load_hook_module()
        n0 = log_size()
        hm._ctx['session'] = sid
        hm.log_error('시험 오류 ' + SECRETS['password'][0] + ' ' + SECRETS['google'][0])
        tail = '\n'.join(log_tail_since(n0))
        self.assertIn('[가림:', tail)
        self.assertNotIn(SECRETS['password'][1], tail)
        self.assertNotIn(SECRETS['google'][1], tail)
        conn = mc.connect()
        try:
            hm.record_event(conn, {'hook_event_name': 'Stop', 'session_id': sid}, False,
                            '시험 ' + SECRETS['google'][0] + ' ' + SECRETS['bearer'][0])
        finally:
            conn.close()
        left = secret_hits_in_db(vals)
        self.assertEqual(left, [], f'DB 에 원문 비밀값: {left}')


class C42_RedactScan(unittest.TestCase):
    """42. redact-scan: 전체 DB 에서 읽기만 · 값을 출력하지 않음. --apply 는 시험 path 에서만(백업 뒤 가림, 다시 0)."""

    def test_scan_and_apply(self):
        vals = [SECRETS['password'][1], SECRETS['jwt'][1], 'PrivScan55']
        ids = [ins_item(P42, 'fact', 'C42 ' + SECRETS['password'][0], body='본문 ' + SECRETS['jwt'][0], tag='c42'),
               ins_item(P42, 'raw', 'C42 raw', body='<private>PrivScan55</private> 끝', tag='c42'),
               ins_item(P42, 'fact', 'C42 깨끗 #10001 1.1.0-r2', body='password 라는 낱말', tag='c42')]
        rc, out, err = memdb('redact-scan', '--path', P42)
        self.assertEqual(rc, 0, err)
        self.assertIn('걸린 행 2', out)
        self.assertIn(f'items#{ids[0]}', out)
        self.assertIn(f'items#{ids[1]}', out)
        self.assertNotIn(f'items#{ids[2]}', out)
        self.assertIn('바꾸지 않음', out)
        for v in vals:
            self.assertNotIn(v, out)
        self.assertEqual(secret_hits_in_db(vals[:1])[0][0], 'items', '읽기만 — 그대로')
        before = set(glob.glob(os.path.join(BACKUP_DIR, 'claude_mem-*.dump')))
        rc, out, err = memdb('redact-scan', '--path', P42, '--apply')
        self.assertEqual(rc, 0, err)
        self.assertIn('가림 적용 2행', out)
        new = set(glob.glob(os.path.join(BACKUP_DIR, 'claude_mem-*.dump'))) - before
        self.assertEqual(len(new), 1, '먼저 백업')
        for f in new:
            os.remove(f)
        self.assertEqual(secret_hits_in_db(vals), [])
        self.assertEqual(title_of(ids[2]), 'C42 깨끗 #10001 1.1.0-r2')
        rc, out, err = memdb('redact-scan', '--path', P42)
        self.assertIn('걸린 행 0', out)

    def test_whole_db_read_only(self):
        n0 = q("select count(*), max(updated_at) from mem.items")[0]
        t0 = time.monotonic()
        rc, out, err = memdb('redact-scan')
        self.assertEqual(rc, 0, err)
        self.assertIn('비밀값 훑기 — 전체', out)
        self.assertNotIn('가림 적용', out)
        for ln in out.splitlines():
            self.assertLessEqual(len(ln), 160)
            self.assertNotRegex(ln, r'password\s*[:=]\s*[^\s\[]', '값을 보이지 않는다')
        print(f'\n  전체 DB redact-scan {time.monotonic() - t0:.1f}s: {out.splitlines()[0]}', file=sys.stderr, end='')
        n1 = q("select count(*), max(updated_at) from mem.items")[0]
        self.assertEqual(n0[0], n1[0])


def c43_transcript(tp, humans, mode='w'):
    write_lines(tp, [tl_user(h) for h in humans], mode=mode)


C43_HUMANS = ['C43 운영 배포는 B안으로 가자', 'C43 운영 DB 는 절대 지우지 마', 'C43 로그 정리해줘 12/20 까지',
              'C43 #10001 완료했어 닫아', 'C43 그냥 잡담 한 줄', 'C43 운영 배포는 B안으로 가자']


class C43_Unconfirmed(unittest.TestCase):
    """43. 사람 입력 3개 이상 · wrap 없이 SessionEnd → 후보(최대 10, 중복 0), wrap 있으면 안 생김, 상태 주입 한 줄,
    pending · confirm(kind 별) · dismiss, find/ask 기본에서 빠짐."""

    def end_session(self, sid, tp):
        rc, _o, el = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'SessionEnd'})
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        ev = last_event(sid, 'SessionEnd')
        self.assertTrue(ev and ev[0], ev)
        return ev

    def unc(self, sid):
        return q("""select id, kind, title, source from mem.items where session_id = %s and status = 'unconfirmed'
                    order by id""", (sid,))

    def test_a_generate_and_cli(self):
        sid = new_sid('c43a')
        tp = os.path.join(SCR, sid + '.jsonl')
        c43_transcript(tp, C43_HUMANS)
        register(sid, path=P43, transcript=tp)
        ev = self.end_session(sid, tp)
        self.assertIn('미확인 후보', ev[1])
        rows = self.unc(sid)
        kinds = {r[2]: r[1] for r in rows}
        self.assertEqual(kinds, {'C43 운영 배포는 B안으로 가자': 'decision', 'C43 운영 DB 는 절대 지우지 마': 'fact',
                                 'C43 로그 정리해줘 12/20 까지': 'todo', 'C43 #10001 완료했어 닫아': 'done'})
        self.assertTrue(all(re.search(r'\.jsonl:\d+$', r[3]) for r in rows), '출처 줄')
        self.assertEqual(q('select ended_at is not null from mem.sessions where session_id = %s', (sid,))[0][0], True)
        # 다시 끝내도(PreCompact 도) 늘지 않음
        self.end_session(sid, tp)
        run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'PreCompact'})
        self.assertEqual(len(self.unc(sid)), 4)
        # 상태 주입 한 줄 · 주의 · 할 일 절에는 없음
        st = state_of(P43)
        n_unc = q("""select count(*) from mem.items where path = %s::ltree and status = 'unconfirmed'
                      and created_at > now() - interval '14 days'""", (P43,))[0][0]
        self.assertGreaterEqual(n_unc, 4)
        self.assertIn(f'미확인 후보 {n_unc}건(wrap 없이 끝난 세션) — memdb pending', st)
        self.assertEqual(st.splitlines()[-2], f'미확인 후보 {n_unc}건(wrap 없이 끝난 세션) — memdb pending',
                         '꼬리 바로 위 한 줄')
        self.assertNotIn('C43 운영 DB', st)
        # pending
        rc, out, err = memdb('pending', '--path', P43)
        self.assertEqual(rc, 0, err)
        self.assertIn(f'미확인 후보 {n_unc}건', out)
        for r in rows:
            self.assertIn(f'#{r[0]} ', out)
        # find/ask 기본에서 빠짐, find --all 에서만
        rc, out, _ = memdb('find', 'C43', '운영', '--path', P43, '-n', '20')
        self.assertNotIn('unconfirmed', out)
        rc, out, _ = memdb('find', 'C43', '운영', '--path', P43, '--history', '-n', '20')
        self.assertNotIn('unconfirmed', out)
        rc, out, _ = memdb('find', 'C43', '운영', '--path', P43, '--all', '-n', '20')
        self.assertIn('unconfirmed', out)
        rc, out, _ = memdb('ask', 'C43 운영 배포 지우지', '--path', P43)
        self.assertNotIn('unconfirmed', out)
        # confirm: kind 바꿔서 · done 은 같은 제목 열린 할 일을 닫음 · dismiss
        byk = {r[1]: r[0] for r in rows}
        todo_same = ins_item(P43, 'todo', 'C43 #10001 완료했어 닫아', tag='c43')
        rc, out, err = memdb('confirm', str(byk['decision']))
        self.assertEqual(rc, 0, err)
        self.assertEqual(q('select kind, status from mem.items where id = %s', (byk['decision'],))[0],
                         ('decision', 'active'))
        rc, out, err = memdb('confirm', str(byk['fact']), '--kind', 'todo')
        self.assertEqual(rc, 0, err)
        self.assertEqual(q('select kind, status from mem.items where id = %s', (byk['fact'],))[0], ('todo', 'open'))
        rc, out, err = memdb('confirm', str(byk['done']))
        self.assertEqual(rc, 0, err)
        self.assertIn(f'닫은 할 일 #{todo_same}', out)
        self.assertEqual(q('select status from mem.items where id = %s', (todo_same,))[0][0], 'done')
        rc, out, err = memdb('confirm', str(byk['done']))
        self.assertEqual(rc, 1, '미확인이 아니면 오류')
        rc, out, err = memdb('dismiss', str(byk['todo']))
        self.assertEqual(rc, 0, err)
        self.assertEqual(q('select status from mem.items where id = %s', (byk['todo'],))[0][0], 'invalid')
        self.assertIn(f'미확인 후보 {n_unc - 4}건' if n_unc > 4 else '', state_of(P43))
        if n_unc == 4:
            self.assertNotIn('미확인 후보', state_of(P43))
        rc, out, _ = memdb('pending', '--path', P43)
        for r in rows:
            self.assertNotIn(f'#{r[0]} ', out)

    def test_b_max10_and_old(self):
        sid = new_sid('c43b')
        tp = os.path.join(SCR, sid + '.jsonl')
        c43_transcript(tp, [f'C43b 할 일 {i}번 처리해줘' for i in range(15)])
        register(sid, path=P43, transcript=tp)
        self.end_session(sid, tp)
        rows = self.unc(sid)
        self.assertEqual(len(rows), 10)
        self.assertEqual(len({r[2] for r in rows}), 10, '중복 0')
        def n_line():
            m = re.search(r'미확인 후보 (\d+)건', state_of(P43))
            return int(m.group(1)) if m else 0
        before = n_line()
        self.assertGreaterEqual(before, 10)
        q("update mem.items set created_at = now() - interval '15 days' where session_id = %s", (sid,))
        self.assertEqual(n_line(), before - 10, '14일 지난 미확인은 상태 줄에서 빠짐')
        rc, out, _ = memdb('hygiene', '--path', P43)
        self.assertIn('14일 넘은 미확인 10', out)
        q("delete from mem.items where session_id = %s", (sid,))

    def test_c_wrap_suppresses(self):
        sid = new_sid('c43c')
        tp = os.path.join(SCR, sid + '.jsonl')
        c43_transcript(tp, C43_HUMANS[:4])
        register(sid, path=P43, transcript=tp)
        rc, _o, _e = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'Stop'})
        self.assertEqual(q('select human_since_wrap from mem.sessions where session_id = %s', (sid,))[0][0], 4)
        rc, out, err = memdb('wrap', '--path', P43, stdin=FOUR.format(ctx='C43c 상태', dec='C43c 결정',
                                                                             todo1='C43c 할 일', todo2='C43c 둘',
                                                                             done='C43c 끝'))
        self.assertEqual(rc, 0, err)
        r = q('select human_since_wrap, last_wrap_at is not null from mem.sessions where session_id = %s', (sid,))[0]
        self.assertEqual(r, (0, True))
        c43_transcript(tp, ['C43c 뒤 입력 하나 해줘', 'C43c 뒤 입력 둘 해줘'], mode='a')
        self.end_session(sid, tp)
        self.assertEqual(self.unc(sid), [], 'wrap 뒤 입력 2개 — 후보 없음')
        # PostCompact 블록도 0 으로
        c43_transcript(tp, ['C43c 셋 해줘'], mode='a')
        run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'Stop'})
        self.assertEqual(q('select human_since_wrap from mem.sessions where session_id = %s', (sid,))[0][0], 3)
        run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'PostCompact',
                  'trigger': 'auto', 'compact_summary': FOUR.format(ctx='C43c 상태2', dec='C43c 결정',
                                                                    todo1='C43c 할 일', todo2='C43c 둘', done='C43c 끝')})
        self.assertEqual(q('select human_since_wrap from mem.sessions where session_id = %s', (sid,))[0][0], 0)
        self.end_session(sid, tp)
        self.assertEqual(self.unc(sid), [])


class C44_AltCandidates(unittest.TestCase):
    """44. 유사 제목 → 출력에 대체 후보, 다른 path · 다른 kind 는 아님, 자동 대체 없음. hygiene 출력 · --inbox."""

    def test_add_wrap_hygiene(self):
        rc, out, err = memdb('add', '--kind', 'decision', '--path', P44,
                             '--title', 'C44 로그 보존 기간은 90일로 정한다 — 이유: 디스크')
        self.assertEqual(rc, 0, err)
        old = mc.parse_id(out.split()[0])
        rc, out, err = memdb('add', '--kind', 'todo', '--path', P44, '--title', 'C44 로그 보존 기간은 90일로 정한다')
        self.assertNotIn('대체 후보', out, '다른 kind 는 후보 아님')
        rc, out, err = memdb('add', '--kind', 'decision', '--path', P44 + '.sub',
                             '--title', 'C44 로그 보존 기간은 90일로 정한다 — 이유: 바꿈')
        self.assertNotIn('대체 후보', out, '다른 path 는 후보 아님')
        rc, out, err = memdb('add', '--kind', 'decision', '--path', P44,
                             '--title', 'C44 로그 보존 기간은 60일로 정한다 — 이유: 바꿈')
        self.assertEqual(rc, 0, err)
        new = mc.parse_id(out.split()[0])
        self.assertRegex(out, rf'대체 후보: #{new} ↔ #{old} \(0\.\d\d\) 「C44 로그 보존 기간은 90일로.*」 — '
                              rf'memdb supersede {old} {new}')
        self.assertEqual(q('select status from mem.items where id = %s', (old,))[0][0], 'active', '자동 대체 없음')
        for ln in out.splitlines():
            self.assertLessEqual(len(ln), 160)
        # wrap 도
        rc, out, err = memdb('wrap', '--path', P44, stdin=FOUR.format(
            ctx='C44 상태', dec='C44 로그 보존 기간은 30일로 정한다', todo1='C44 다른 할 일', todo2='C44 다른 할 일 둘',
            done='C44 끝'))
        self.assertEqual(rc, 0, err)
        self.assertIn('대체 후보:', out)
        self.assertLessEqual(len(out.splitlines()), 10)
        # hygiene
        rc, out, err = memdb('hygiene', '--path', P44)
        self.assertEqual(rc, 0, err)
        self.assertRegex(out, r'비슷한 결정 쌍\(둘 다 active\) [1-9]')
        self.assertRegex(out, r'비슷한 열린 할 일 쌍 [1-9]')
        self.assertIn(f'#{old} ↔ #{new}', out)
        self.assertIn('90일 넘은 열린 할 일', out)
        for ln in out.splitlines():
            self.assertLessEqual(len(ln), 160)
        n0 = q('select count(*) from mem.inbox where to_path = %s::ltree', (P44,))[0][0]
        rc, out, err = memdb('hygiene', '--path', P44, '--inbox')
        self.assertIn('inbox 에 넣음', out)
        r = q("""select body, note_id from mem.inbox where to_path = %s::ltree order by id desc limit 1""", (P44,))[0]
        self.assertIn('주간 위생', r[0])
        self.assertIsNotNone(r[1])
        self.assertEqual(q('select count(*) from mem.inbox where to_path = %s::ltree', (P44,))[0][0], n0 + 1)

    def test_post_compact_count(self):
        def alt_n():
            m = re.search(r'대체 후보 (\d+)건\(요약에서 넣은 항목\) — memdb hygiene', state_of(P44H))
            return int(m.group(1)) if m else 0
        n0 = alt_n()
        sid = new_sid('c44')
        register(sid, path=P44H)
        ins_item(P44H, 'todo', 'C44p 운영 서버 인증서 갱신 일정 확인하기', tag='c44')
        rc, _o, _e = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'hook_event_name': 'PostCompact', 'trigger': 'auto',
                               'compact_summary': FOUR.format(ctx='C44p 상태', dec='C44p 결정',
                                                              todo1='C44p 운영 서버 인증서 갱신 일정 확인',
                                                              todo2='C44p 둘', done='C44p 끝')})
        self.assertEqual(rc, 0)
        # 이 요약이 넣은 할 일이 옛 할 일과 비슷 → 줄의 수가 는다(같은 꼴 「— 이유: 시험 …」 결정도 앞 시험 결정과 비슷할 수 있다)
        nid, nt = q("""select id, title from mem.items where session_id = %s and kind = 'todo'
                        and title like 'C44p 운영 서버 인증서 갱신 일정 확인%%'""", (sid,))[0]
        conn = mc.connect()
        try:
            self.assertTrue(mc.similar_items(conn, P44H, 'todo', nt, nid))
        finally:
            conn.close()
        self.assertGreaterEqual(alt_n(), n0 + 1)
        self.assertEqual(q("select count(*) from mem.items where title like 'C44p 운영%%' and status = 'open'")[0][0], 2,
                         '자동 대체 없음')


class C45_BackgroundStart(unittest.TestCase):
    """45. SessionStart 백그라운드(위생 · 따라잡기)가 훅 시간에 더해지지 않음(≤0.3초), 두 번 동시에 돌지 않음(잠금)."""

    def wait_event(self, sid, ev, timeout=60):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            r = last_event(sid, ev)
            if r:
                return r
            time.sleep(0.3)
        return None

    def test_a_hygiene_spawn(self):
        sid = new_sid('c45')
        register(sid, path=P45H)
        ins_item(P45C, 'todo', 'C45 운영 서버 인증서 갱신 일정 확인하기', tag='c45')
        ins_item(P45C, 'todo', 'C45 운영 서버 인증서 갱신 일정 확인', tag='c45')
        q("""insert into mem.meta(key, value, updated_at) values ('last_hygiene_at', 'x', now() - interval '8 days')
             on conflict (key) do update set value = 'x', updated_at = now() - interval '8 days'""")
        q("delete from mem.meta where key = 'hygiene_spawned_at'")
        env = {'MEMDB_BG': 'on', 'MEMDB_HYGIENE_PATHS': P45C}
        rc, out, el = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'hook_event_name': 'SessionStart',
                                'source': 'startup'}, env=env)
        self.assertEqual(rc, 0)
        ev = last_event(sid, 'SessionStart')
        self.assertIn('위생 띄움', ev[1])
        self.assertLessEqual(ev[2], 300, f'SessionStart {ev[2]}ms')
        bg = self.wait_event(sid, 'bg-hygiene')
        self.assertIsNotNone(bg, '백그라운드 위생이 돌지 않음')
        self.assertTrue(bg[0], bg)
        self.assertIn(f'{P45C} inbox#', bg[1])
        r = q("select updated_at > now() - interval '5 minutes' from mem.meta where key = 'last_hygiene_at'")
        self.assertTrue(r[0][0])
        # 다시 SessionStart → 7일 안이라 띄우지 않음
        rc, out, el = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'hook_event_name': 'SessionStart',
                                'source': 'startup'}, env=env)
        self.assertNotIn('위생 띄움', last_event(sid, 'SessionStart')[1])

    def test_b_lock(self):
        for what, key, args in (('hygiene', 'hygiene', []), ('catchup', 'catchup:' + P45H, [P45H])):
            sid = new_sid('c45l')
            hold = psycopg2.connect(TEST_DSN)
            hold.autocommit = True
            try:
                with hold.cursor() as c:
                    c.execute('select pg_try_advisory_lock(7302, hashtext(%s))', (key,))
                    self.assertTrue(c.fetchone()[0])
                e = dict(os.environ, MEMDB_HYGIENE_PATHS=P45C)
                p = subprocess.run([PY, HOOK, '--bg', what, *args, sid], env=e, capture_output=True, timeout=60)
                self.assertEqual(p.returncode, 0)
                r = last_event(sid, 'bg-' + what)
                self.assertIn('잠금 못 잡음', r[1], what)
            finally:
                hold.close()
            p = subprocess.run([PY, HOOK, '--bg', what, *args, sid], env=e, capture_output=True, timeout=120)
            r = last_event(sid, 'bg-' + what)
            self.assertNotIn('잠금 못 잡음', r[1], what)
            self.assertTrue(r[0], r)
        # 동시에 둘: 둘 다 끝나고 둘 중 하나 이상은 잠금으로 건너뛰거나, 순서대로 돌아 결과가 하나뿐(중복 inbox 없음)
        sid = new_sid('c45c')
        e = dict(os.environ, MEMDB_HYGIENE_PATHS=P45C)
        ps = [subprocess.Popen([PY, HOOK, '--bg', 'hygiene', sid], env=e) for _ in range(2)]
        for p in ps:
            p.wait(timeout=120)
        notes = [r[0] for r in q("select note from mem.hook_events where session_id = %s and event = 'bg-hygiene'",
                                 (sid,))]
        self.assertEqual(len(notes), 2, notes)


class C46_SessionEndBudget(unittest.TestCase):
    """46. SessionEnd 1.2초 예산 — 큰 transcript 는 일부만 뽑고 exit 0, 다음 SessionStart 의 따라잡기가 나머지를 뽑아 누락 0."""

    N = 3000

    def test_budget_and_catchup(self):
        sid = new_sid('c46')
        tp = os.path.join(SCR, sid + '.jsonl')
        humans = [f'C46 사람 {i} ' + '가나다라마바사' * 200 for i in range(self.N)]
        write_lines(tp, [tl_user(h) for h in humans], mode='w')
        register(sid, path=P46, transcript=tp)
        rc, _o, el = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp, 'hook_event_name': 'SessionEnd'})
        self.assertEqual(rc, 0)
        self.assertLess(el, 1.2 + 0.35, f'SessionEnd {el:.2f}s')
        line, cut = q('select last_extract_line, extract_cut from mem.sessions where session_id = %s', (sid,))[0]
        self.assertLess(line, self.N, '큰 transcript 는 일부만')
        self.assertTrue(cut)
        # env 로 예산 줄이기(…SESSIONEND_HOOKS_TIMEOUT_MS − 0.3초)
        rc, _o, el2 = run_hook({'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp,
                                'hook_event_name': 'SessionEnd'},
                               env={'CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS': '800'})
        self.assertEqual(rc, 0)
        self.assertLess(el2, 0.5 + 0.35, f'SessionEnd(env 800ms) {el2:.2f}s')
        # 다른 세션의 SessionStart → 백그라운드 따라잡기
        sid2 = new_sid('c46s')
        register(sid2, path=P46)
        q("""insert into mem.meta(key, value, updated_at) values ('last_hygiene_at', 'x', now())
             on conflict (key) do update set value = 'x', updated_at = now()""")
        q("delete from mem.meta where key = %s", (f'catchup_spawned_at:{P46}',))
        rc, _o, _e = run_hook({'session_id': sid2, 'cwd': CWD_PROJ, 'hook_event_name': 'SessionStart',
                               'source': 'startup'}, env={'MEMDB_BG': 'on', 'MEMDB_HYGIENE_PATHS': P45C})
        ev = last_event(sid2, 'SessionStart')
        self.assertIn('따라잡기 띄움', ev[1])
        self.assertLessEqual(ev[2], 300, f'SessionStart {ev[2]}ms')
        t0 = time.monotonic()
        while time.monotonic() - t0 < 240:
            r = last_event(sid2, 'bg-catchup')
            if r:
                break
            time.sleep(0.5)
        self.assertIsNotNone(r, '따라잡기가 끝나지 않음')
        self.assertTrue(r[0], r)
        line, cut = q('select last_extract_line, extract_cut from mem.sessions where session_id = %s', (sid,))[0]
        self.assertEqual((line, cut), (self.N, False))
        got = q("""select count(*), count(distinct source) from mem.items
                   where session_id = %s and kind = 'raw' and title like '사람 입력:%%'""", (sid,))[0]
        self.assertEqual(got, (self.N, self.N), '줄 누락 · 중복 0')
        q('delete from mem.items where session_id = %s', (sid,))     # 큰 원문은 바로 지운다(모듈 정리 시간을 줄이게)


class C47_MetaHuman(unittest.TestCase):
    """0.8.2: MEMDB_META_HUMAN=telegram 이면 isMeta 인 텔레그램 채널 입력을 사람 입력으로(감싼 태그는 벗김), 꺼져 있으면 지금처럼 뺀다.
    다른 세션 메시지 · 정기 작업 입력(isMeta)은 켜도 뺀다."""

    TG = '<channel source="plugin:telegram:telegram" chat_id="1" message_id="2" user="u" ts="2026-12-17T01:00:00Z">C47 채널 입력\n둘째 줄</channel>'

    def lines(self):
        def meta(text, origin):
            return j({'type': 'user', 'uuid': str(uuid.uuid4()), 'timestamp': '2026-12-16T03:00:00Z', 'isMeta': True,
                      'origin': origin, 'message': {'role': 'user', 'content': text}})
        def att(text, origin):
            return j({'type': 'attachment', 'uuid': str(uuid.uuid4()), 'timestamp': '2026-12-16T03:00:00Z',
                      'attachment': {'type': 'queued_command', 'prompt': text, 'origin': origin, 'commandMode': 'prompt',
                                     'isMeta': True}})
        ch = lambda mid, body: ('<channel source="plugin:telegram:telegram" chat_id="1" message_id="%s" user="u" '
                                'ts="2026-12-17T01:00:00Z">%s</channel>' % (mid, body))
        return [
            att(ch(7, 'C47 도중 입력'), {'kind': 'channel'}),
            meta(ch(7, 'C47 도중 입력'), {'kind': 'channel'}),      # 같은 message_id — 겹치지 않아야
            att(ch(8, 'C47 도중 둘'), {'kind': 'channel'}),
            att('[SCHEDULED TASK] C47 도중 정기', {}),
            meta(self.TG, {'kind': 'channel'}),
            meta('<channel source="plugin:other:x" chat_id="1">C47 다른 채널</channel>', {'kind': 'channel'}),
            meta('[SCHEDULED TASK] C47 정기 입력', {}),
            meta('C47 다른 세션 메시지', {'kind': 'peer'}),
            tl_user('C47 보통 입력'),
        ]

    def run_with(self, tag, env):
        sid = new_sid(tag)
        tp = os.path.join(SCR, sid + '.jsonl')
        write_lines(tp, self.lines(), mode='w')
        register(sid, transcript=tp)
        rc, out, _ = run_hook({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': CWD_PROJ, 'transcript_path': tp}, env=env)
        self.assertEqual((rc, out), (0, ''))
        return sorted(r[2] for r in q("""select id, title, body from mem.items where session_id = %s and kind = 'raw'
                                         and title like '사람 입력:%%'""", (sid,)))

    def test_off_by_default(self):
        self.assertEqual(self.run_with('c47a', None), ['C47 보통 입력'])

    def test_telegram_on(self):
        got = self.run_with('c47b', {'MEMDB_META_HUMAN': 'telegram'})
        self.assertEqual(got, ['C47 도중 둘', 'C47 도중 입력', 'C47 보통 입력', 'C47 채널 입력\n둘째 줄'])

    def test_unknown_value_keeps_off(self):
        self.assertEqual(self.run_with('c47c', {'MEMDB_META_HUMAN': 'peer'}), ['C47 보통 입력'])


if __name__ == '__main__':
    unittest.main()
