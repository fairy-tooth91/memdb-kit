#!/usr/bin/env python3
"""13절 0.8.0 시험 — 세션 간 일 시키기(같은 기기) + wrap 결함(닫힘 없는 <private> 이 뒤 블록을 지움).
운영판 시험(C13W · C48 · C49 · C50)을 kit 시험 틀(test_memdb · kit_testlib 의 임시 DB)로 옮긴 것.
- C13W  wrap · PostCompact: 닫힘 없는 <private> 뒤의 「## 끝난 일」 블록이 살아 있고, 가린 글은 DB 에 없다
- C48   task put --to a,b,c: note 하나 · task 셋(같은 note), 본문 · 제목 비밀값 가림, 출력은 수신자마다 「task#N」 신호 줄,
        --batch 한 번에(같은 본문은 note 하나)
- C49   take(open → taken, 진행 중 할 일) · done(할 일 닫힘, 결과 note) · fail · ask · show · list --status · who(쉼/일함 ·
        살아 있음 판정 · 처음 연 폴더 기준)
- C50   UserPromptSubmit: 새 일 한 줄(≤300자) 한 번만, 신호(task#N)로 깨운 입력은 본문을 붙이고 가져감,
        보낸 path 에 끝남 한 줄 한 번만, SessionStart 상태 주입에 보인 일은 다음 입력에 다시 안 붙음, 훅 < 2초
실행: MEMDB_TEST_ADMIN_DSN="host=<소켓 폴더> dbname=postgres" python3 tests/test_tasks.py -v
시험 DB · 임시 폴더는 test_memdb 의 것(이 모듈이 만들고 지운다). SendMessage 는 시험하지 않는다 — 출력 글만 본다.
"""

import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import test_memdb as T  # noqa: E402  (도우미 — MEMDB_ROOTS_FILE · MEMDB_BG=off 도 이 import 가 건다)

sys.path.insert(0, T.LIB)
import memdb_core as mc  # noqa: E402

XH = T.HOOK_PATH + '.c13'          # ws.proj.memdbtest_tmp.c13 — 기본 범위(ws.proj 아래 전부)
XC = T.CLI_PATH + '.c13'           # ws.memdbtest_tmp.c13
HUB = XH + '.hub'
ROOMS = [XH + '.r1', XH + '.r2', XH + '.r3']
XC_ROOMS = [XC + '.room', XC + '.room2']   # C49 받는 곳 — task put 범위 검사(_task_to)를 통과하게 범위 파일에 넣는다
ENV = None

TAG = 'c13'


def _kit_env(paths, extra=None):
    """운영판 시험의 주입 스위치(주입할 path 목록) → kit 설정: 그 path 들의 폴더(정확히) + 기본 범위를 든 범위 파일,
    주입 켬. 이 프로세스의 memdb_core 도 같은 범위 파일을 쓰게 한다(read_roots 기본값)."""
    fp = os.path.join(T.SCR, 'roots_' + TAG)
    with open(T.DEFAULT_ROOTS, encoding='utf-8') as f:
        body = f.read().rstrip('\n') + '\n'
    body += ''.join(T.ltree_dir(p) + '\n' for p in paths)
    with open(fp, 'w', encoding='utf-8') as f:
        f.write(body)
    mc.ROOTS_FILE = fp
    env = {'MEMDB_ROOTS_FILE': fp, 'MEMDB_INJECT': '1', 'MEMDB_CLAUDE_PID': '0'}
    env.update(extra or {})
    return env


def cleanup():
    for p in (XH, XC):
        T.q('delete from mem.tasks where to_path <@ %s::ltree or from_path <@ %s::ltree', (p, p))
        T.q('delete from mem.items where path <@ %s::ltree', (p,))
        T.q('delete from mem.notes where path <@ %s::ltree', (p,))
        T.q('delete from mem.inbox where to_path <@ %s::ltree', (p,))
    T.q("delete from mem.hook_events where session_id like 'memdbtest-c13-%%'")
    T.q("delete from mem.sessions where session_id like 'memdbtest-c13-%%'")


def setUpModule():
    global ENV
    T.setUpModule()
    cleanup()
    ENV = _kit_env([HUB] + ROOMS + XC_ROOMS)


def tearDownModule():
    T.tearDownModule()


def sid(tag):
    return T.new_sid('c13' + tag).replace('memdbtest-c13', 'memdbtest-c13-', 1)


def hook(s, ev, **kw):
    rc, out, el = T.run_hook({'session_id': s, 'cwd': T.CWD_PROJ, 'hook_event_name': ev, **kw}, env=ENV)
    ctx = ''
    if out.strip():
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
    return rc, ctx, el


def put(*args, stdin=None, frm=HUB):
    # ENV(범위 파일) — 받는 곳이 범위 파일에 있어야 put 이 받는다
    rc, out, err = T.memdb('task', 'put', '--path', frm, *args, stdin=stdin, env=ENV)
    return rc, out, err


def tids(out):
    return [int(x) for x in re.findall(r'^task#(\d+) ', out, re.M)]


def xs_prompt(body):
    return ('Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/cc-socks/1.sock" '
            f'from-name="시험" from-mode="prompting">\n{body}\n</cross-session-message>')


# ---------------------------------------------------------------- 12-17 wrap 결함

BLOCKS_PRIV = """## 현재 상태
- C13W 상태
## 결정
- C13W 결정 — 이유: 시험 — 정한 사람: 사용자
## 할 일
- C13W 할 일: CLAUDE.md 「memdb 운영」에 <private> 태그 규칙 넣기 PrivTail13W 숨김
- C13W 할 일 둘
## 끝난 일
- C13W 끝난 일 살아 있음
"""


class C13W_WrapPrivateKeepsLaterBlocks(unittest.TestCase):

    def test_redact_blocks_mode(self):
        t, h = mc.redact(BLOCKS_PRIV, blocks=True)
        self.assertIn('## 끝난 일\n- C13W 끝난 일 살아 있음', t)
        self.assertNotIn('PrivTail13W', t)
        self.assertNotIn('C13W 할 일 둘', t, '같은 블록 안 뒤 줄은 가린다(제목 앞까지)')
        self.assertEqual(h.get('private'), 1)
        # 닫힌 쌍은 제목을 넘어도 통째로
        t2, _ = mc.redact('앞 <private>\n## 숨은 제목\nPrivPair13W\n</private>\n## 끝난 일\n- 남음', blocks=True)
        self.assertNotIn('PrivPair13W', t2)
        self.assertNotIn('숨은 제목', t2)
        self.assertIn('## 끝난 일\n- 남음', t2)
        # **굵은 제목** 줄도 경계
        t3, _ = mc.redact('- a <private> PrivBold13W\n**끝난 일**\n- b', blocks=True)
        self.assertEqual(t3, '- a [private 생략]\n**끝난 일**\n- b')
        # 기본(블록 아님)은 예전대로 글 끝까지
        self.assertEqual(mc.redact('앞 <private>x\n## 끝난 일\n- y')[0], '앞 [private 생략]')

    def test_wrap_cli(self):
        rc, out, err = T.memdb('wrap', '--path', XC, stdin=BLOCKS_PRIV)
        self.assertEqual(rc, 0, err)
        self.assertNotIn('블록 빠짐', out)
        self.assertRegex(out, r'done 1')
        got = T.q("select kind, title from mem.items where path = %s::ltree and kind in ('done', 'todo') order by id",
                  (XC,))
        self.assertIn(('done', 'C13W 끝난 일 살아 있음'), got)
        self.assertEqual(T.secret_hits_in_db(['PrivTail13W']), [])

    def test_post_compact(self):
        s = sid('pc')
        T.register(s, path=XH + '.pc')
        rc, _ctx, el = hook(s, 'PostCompact', trigger='auto', compact_summary='요약 본문\n' + BLOCKS_PRIV)
        self.assertEqual(rc, 0)
        ok, note, _ms = T.last_event(s, 'PostCompact')
        self.assertTrue(ok, note)
        self.assertNotIn('블록 빠짐', note)
        got = T.q("select title from mem.items where path = %s::ltree and kind = 'done'", (XH + '.pc',))
        self.assertEqual(got, [('C13W 끝난 일 살아 있음',)])
        self.assertEqual(T.secret_hits_in_db(['PrivTail13W']), [])


# ---------------------------------------------------------------- 48

class C48_Put(unittest.TestCase):

    def test_put_three_one_note(self):
        S = T.SECRETS
        body = f'C48 본문 첫 줄\n{S["password"][0]} 둘째 줄\n' + 'ㄱ' * 50
        rc, out, err = put('--to', ','.join(ROOMS), '--title', 'C48 일 ' + S['github'][0], stdin=body)
        self.assertEqual(rc, 0, err)
        ids = tids(out)
        self.assertEqual(len(ids), 3, out)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3, '수신자마다 한 줄')
        for ln in lines:
            self.assertRegex(ln, r'^task#\d+ → ')
            self.assertLessEqual(len(ln), mc.LINE_MAX)
            self.assertIn('열린 세션 없음', ln)          # 시험 path 에는 세션이 없다
        rows = T.q('select to_path::text, note_id, status, from_path::text from mem.tasks where id = any(%s) order by id',
                   (ids,))
        self.assertEqual([r[0] for r in rows], ROOMS)
        self.assertEqual(len({r[1] for r in rows}), 1, '같은 note')
        self.assertIsNotNone(rows[0][1])
        self.assertEqual({r[2] for r in rows}, {'open'})
        self.assertEqual({r[3] for r in rows}, {HUB})
        self.assertEqual(T.q('select count(*) from mem.notes where id = %s', (rows[0][1],))[0][0], 1)
        self.assertEqual(T.secret_hits_in_db([S['password'][1], S['github'][1]]), [])

    def test_batch(self):
        lines = [json.dumps({'to': ROOMS[0], 'title': 'C48b 하나', 'body': '같은 본문 C48b'}, ensure_ascii=False),
                 json.dumps({'to': [ROOMS[1], ROOMS[2]], 'title': 'C48b 둘', 'body': '같은 본문 C48b', 'urgent': True},
                            ensure_ascii=False),
                 json.dumps({'to': ROOMS[0], 'title': 'C48b 셋'}, ensure_ascii=False)]
        rc, out, err = put('--batch', '-', stdin='\n'.join(lines) + '\n')
        self.assertEqual(rc, 0, err)
        ids = tids(out)
        self.assertEqual(len(ids), 4, out)
        rows = T.q('select title, note_id, urgent from mem.tasks where id = any(%s) order by id', (ids,))
        self.assertEqual(len({r[1] for r in rows if r[1]}), 1, '같은 본문은 note 하나')
        self.assertIsNone(rows[3][1])
        self.assertEqual([r[2] for r in rows], [False, True, True, False])
        # 잘못된 줄이면 아무것도 넣지 않는다
        n0 = T.q('select count(*) from mem.tasks where from_path = %s::ltree', (HUB,))[0][0]
        rc, out, err = put('--batch', '-', stdin=lines[0] + '\n{"to": "x"}\n')
        self.assertEqual(rc, 1)
        self.assertIn('2번째 줄', err)
        self.assertEqual(T.q('select count(*) from mem.tasks where from_path = %s::ltree', (HUB,))[0][0], n0)

    def test_send_old_form(self):
        rc, out, err = T.memdb('task', 'send', '--to', XC + '.old', '--title', 'C48 예전 꼴', '--body', '본문',
                               env={'MEMDB_PATH': XC})
        self.assertEqual(rc, 0, err)
        self.assertRegex(out.strip(), r'^task#\d+$')


# ---------------------------------------------------------------- 49

class C49_Lifecycle(unittest.TestCase):

    def put_one(self, to, title, body='C49 본문 ' + 'ㄴ' * 30):
        rc, out, err = put('--to', to, '--title', title, stdin=body)
        self.assertEqual(rc, 0, err)
        return tids(out)[0]

    def test_take_done(self):
        to = XC + '.room'
        tid = self.put_one(to, 'C49 할 일 하나')
        rc, out, err = T.memdb('task', 'take', str(tid), '--max', '10', env={'CLAUDE_SESSION_ID': 'memdbtest-c13-take'})
        self.assertEqual(rc, 0, err)
        self.assertIn('taken', out)
        self.assertIn('남음', out, '--max 로 자르면 이어 읽기 안내')
        st, todo, tsess = T.q('select status, todo_id, taken_session from mem.tasks where id = %s', (tid,))[0]
        self.assertEqual((st, tsess), ('taken', 'memdbtest-c13-take'))
        self.assertEqual(T.q('select kind, status, path::text, title from mem.items where id = %s', (todo,))[0][:3],
                         ('todo', 'open', to))
        rc, out, _e = T.memdb('state', '--path', to)
        self.assertIn(f'task#{tid} 진행 중({HUB} 지시)', out, '열린 할 일에 진행 중 표시')
        self.assertNotIn('## 받은 일', out, '가져간 일은 받은 일 절에 다시 안 나옴')
        long_res = '결과 첫 줄 C49\n' + '자세한 결과 ' * 60
        rc, out, err = T.memdb('task', 'done', str(tid), '--result', '-', stdin=long_res)
        self.assertEqual(rc, 0, err)
        st, res, fin = T.q('select status, result, finished_at from mem.tasks where id = %s', (tid,))[0]
        self.assertEqual(st, 'done')
        self.assertIsNotNone(fin)
        self.assertRegex(res, r'^결과 첫 줄 C49 \(note#\d+\)$', '긴 결과는 note, result 는 첫 줄 + note 번호')
        self.assertEqual(T.q('select status from mem.items where id = %s', (todo,))[0][0], 'done')
        rc, out, err = T.memdb('task', 'done', str(tid))
        self.assertEqual(rc, 1)
        self.assertIn('이미 done', err)

    def test_fail_ask_show_list(self):
        to = XC + '.room2'
        a = self.put_one(to, 'C49 실패할 일')
        b = self.put_one(to, 'C49 물을 일')
        rc, out, err = T.memdb('task', 'fail', str(a), '--result', '권한 없음')
        self.assertEqual(rc, 0, err)
        self.assertEqual(T.q('select status, result from mem.tasks where id = %s', (a,))[0], ('failed', '권한 없음'))
        todo = T.q('select todo_id from mem.tasks where id = %s', (a,))[0][0]
        self.assertEqual(T.q('select status from mem.items where id = %s', (todo,))[0][0], 'invalid')
        rc, out, err = T.memdb('task', 'ask', str(b), 'A안', 'B안', '중', '무엇?')
        self.assertEqual(rc, 0, err)
        self.assertIn('질문 적음', out)
        self.assertEqual(T.q('select question from mem.tasks where id = %s', (b,))[0][0], 'A안 B안 중 무엇?')
        rc, out, err = T.memdb('task', 'show', str(a), f'task#{b}', '999999999')
        self.assertEqual(rc, 0, err)
        ls = out.strip().splitlines()
        self.assertIn('failed', ls[0])
        self.assertIn('→ 권한 없음', ls[0])
        self.assertIn('질문: A안 B안 중 무엇?', ls[1])
        self.assertIn('없음: task#999999999', ls[2])
        self.assertEqual([r[0] is not None for r in T.q('select reported_at from mem.tasks where id = any(%s) order by id',
                                                         ([a, b],))], [True, True], 'show 하면 본 것으로')
        rc, out, err = T.memdb('task', 'list', '--to', to, '--status', 'failed')
        self.assertEqual(rc, 0, err)
        self.assertEqual(tids(out), [a])
        rc, out, err = T.memdb('task', 'list', '--to', to, '--status', 'nope')
        self.assertEqual(rc, 1)

    def test_who(self):
        p = XC + '.who'
        s1, s2, s3 = sid('w1'), sid('w2'), sid('w3')
        T.q("""insert into mem.sessions(session_id, path, cwd, last_seen_at, last_event, last_event_at, ended_at)
               values (%s, %s::ltree, '/x', now(), 'Stop', now() - interval '1 minute', null),
                      (%s, %s::ltree, '/x/moved', now(), 'UserPromptSubmit', now() - interval '2 hour', null),
                      (%s, %s::ltree, '/x', now() - interval '1 hour', 'SessionEnd', now() - interval '1 hour',
                       now() - interval '1 hour')""", (s1, p, s2, p, s3, p))
        rows = {d['session_id']: d for d in mc.who_rows(mc.connect(), p)}
        self.assertEqual(rows[s1]['state'], '쉼')
        self.assertEqual(rows[s2]['state'], '일함?', 'UserPromptSubmit 뒤 30분 넘음')
        self.assertIsNone(rows[s1]['alive'], 'pid 기록 없음 → 모름')
        self.assertIs(rows[s3]['alive'], False, 'SessionEnd 뒤 → 끝남')
        rc, out, err = T.memdb('who', p)
        self.assertEqual(rc, 0, err)
        self.assertIn('끝남 1', out.splitlines()[0])
        self.assertIn(s1[:8], out)
        # 살아 있음 판정: claude pid 가 살아 있고 그 pid 의 가장 최근 세션일 때만(/clear 뒤 옛 세션은 끝남)
        T.q("update mem.sessions set claude_pid = 4242, peer_addr = 'uds:/tmp/cc-socks/4242.sock' where session_id = any(%s)",
            ([s1, s2],))
        T.q("update mem.sessions set last_event_at = now() - interval '3 hour' where session_id = %s", (s2,))
        old = mc._proc_comm
        mc._proc_comm = lambda pid: 'claude' if int(pid) == 4242 else None
        try:
            conn = mc.connect()
            rows = {d['session_id']: d for d in mc.who_rows(conn, p)}
            self.assertIs(rows[s1]['alive'], True)
            self.assertIs(rows[s2]['alive'], False, '같은 pid 의 옛 세션')
            hint = mc.wake_hint(conn, 1, p)
            self.assertIn('SendMessage to=uds:/tmp/cc-socks/4242.sock 「task#1」', hint)
            T.q("update mem.sessions set last_event = 'UserPromptSubmit', last_event_at = now() where session_id = %s",
                (s1,))
            hint = mc.wake_hint(conn, 1, p)
            self.assertIn('일하는 중 — 깨우지 않음', hint, '몰입 중인 세션은 깨우지 않는다')
            conn.close()
        finally:
            mc._proc_comm = old


# ---------------------------------------------------------------- 50

class C50_HookLines(unittest.TestCase):

    def test_inbound_outbound(self):
        room, hubs, rs = ROOMS[0], sid('hub'), sid('room')
        T.register(hubs, path=HUB)
        T.register(rs, path=room)
        a = tids(put('--to', room, '--title', 'C50 일 하나', stdin='C50 본문 하나')[1])[0]
        b = tids(put('--to', room, '--title', 'C50 일 둘', '--urgent', stdin='C50 본문 둘')[1])[0]
        rc, ctx, el = hook(rs, 'UserPromptSubmit', prompt='안녕')
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        line = [x for x in ctx.split('\n') if x.startswith('[memdb 일 ')]
        self.assertEqual(len(line), 1, ctx)
        self.assertLessEqual(len(line[0]), mc.TASK_LINE_MAX)
        self.assertIn(f'task#{a}', line[0])
        self.assertIn(f'task#{b} [긴급]', line[0])
        self.assertLess(line[0].index(f'task#{b}'), line[0].index(f'task#{a}'), '긴급 먼저')
        rc, ctx, _el = hook(rs, 'UserPromptSubmit', prompt='다음')
        self.assertNotIn('[memdb 일', ctx, '같은 일 반복 없음')
        # 신호(task#N)로 깨운 입력 → 본문을 붙이고 가져감
        rc, ctx, el = hook(rs, 'UserPromptSubmit', prompt=xs_prompt(f'task#{a}'))
        self.assertEqual(rc, 0)
        self.assertIn(f'[memdb 일 task#{a} — from {HUB}', ctx)
        self.assertIn('C50 본문 하나', ctx)
        self.assertNotIn('C50 본문 둘', ctx)
        self.assertEqual(T.q('select status, taken_session from mem.tasks where id = %s', (a,))[0], ('taken', rs))
        # 끝냄 → 보낸 path 다음 입력에 한 줄 한 번
        rc, out, err = T.memdb('task', 'done', str(a), '--result', 'C50 다 함')
        self.assertEqual(rc, 0, err)
        rc, out, err = T.memdb('task', 'ask', str(b), 'C50 질문?')
        rc, ctx, _el = hook(hubs, 'UserPromptSubmit', prompt='진행 어때')
        line = [x for x in ctx.split('\n') if x.startswith('[memdb 일 끝 ')]
        self.assertEqual(len(line), 1, ctx)
        self.assertIn(f'task#{a} done: C50 다 함', line[0])
        self.assertIn(f'task#{b} 질문: C50 질문?', line[0])
        self.assertLessEqual(len(line[0]), mc.TASK_LINE_MAX)
        rc, ctx, _el = hook(hubs, 'UserPromptSubmit', prompt='또')
        self.assertNotIn('[memdb 일 끝', ctx, '끝남 알림 반복 없음')
        ok, note, _ms = T.last_event(hubs, 'UserPromptSubmit')
        self.assertTrue(ok, note)
        ev = T.q('select last_event from mem.sessions where session_id = %s', (rs,))[0][0]
        self.assertEqual(ev, 'UserPromptSubmit')

    def test_generic_signal_and_cap(self):
        room, rs = ROOMS[1], sid('room2')
        T.register(rs, path=room)
        ids = tids(put('--to', room, '--title', 'C50c ' + '긴 제목 ' * 12, stdin='C50c 본문')[1])
        rc, ctx, _el = hook(rs, 'UserPromptSubmit', prompt=xs_prompt('memdb 일'))
        self.assertIn(f'[memdb 일 task#{ids[0]}', ctx, '일반 신호는 아직 안 붙인 일 전부')
        # 한 줄 상한 — 일 여러 건이 300자를 넘으면 들어간 것만 붙인 것으로
        many = []
        for k in range(8):
            many += tids(put('--to', room, '--title', f'C50m {k} ' + '꽤 긴 제목 글 ' * 6)[1])
        rc, ctx, _el = hook(rs, 'UserPromptSubmit', prompt='다음')
        line = [x for x in ctx.split('\n') if x.startswith('[memdb 일 ')][0]
        self.assertLessEqual(len(line), mc.TASK_LINE_MAX)
        self.assertIn(' 외 ', line)
        shown = [int(x) for x in re.findall(r'task#(\d+)', line)]
        dl = T.q('select id from mem.tasks where id = any(%s) and delivered_at is not null', (many,))
        self.assertEqual(sorted(r[0] for r in dl), sorted(shown), '한 줄에 들어간 것만 붙인 것으로')
        rc, ctx, _el = hook(rs, 'UserPromptSubmit', prompt='또')
        line2 = [x for x in ctx.split('\n') if x.startswith('[memdb 일 ')][0]
        self.assertFalse(set(shown) & {int(x) for x in re.findall(r'task#(\d+)', line2)}, '남은 것만 다시')

    def test_session_start_state(self):
        room, rs = ROOMS[2], sid('room3')
        T.register(rs, path=room)
        tid = tids(put('--to', room, '--title', 'C50s 일')[1])[0]
        rc, ctx, el = hook(rs, 'SessionStart', source='startup')
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        self.assertIn('## 받은 일', ctx)
        self.assertIn(f'- task#{tid} ', ctx)
        rc, ctx, _el = hook(rs, 'UserPromptSubmit', prompt='안녕')
        self.assertNotIn(f'task#{tid}', ctx, '상태 주입에 보인 일은 다음 입력에 다시 안 붙음')
        # 보낸 쪽 상태 「보낸 일」
        hubs = sid('hub3')
        T.register(hubs, path=HUB)
        rc, ctx, _el = hook(hubs, 'SessionStart', source='startup')
        self.assertIn('## 보낸 일', ctx)
        self.assertRegex(ctx, rf'- task#{tid} → {re.escape(room)} open')


if __name__ == '__main__':
    unittest.main()
