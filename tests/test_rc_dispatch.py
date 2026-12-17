#!/usr/bin/env python3
"""13절 0.8.1 시험 — 다른 기기(Remote Control) · transport · 허브 배달원.
운영판 시험(B48 · B51 · B51s · B51t · B52 · B5)을 kit 시험 틀(test_memdb · kit_testlib 의 임시 DB)로 옮긴 것.
- B48  rc 대상 put: 압축 글(머리 `[task#N 보낸곳 · 제목 · note#M]` + 본문, ≤1,500자 · 긴 본문은 요점만 + 원본 note),
       비밀값 가림, 같은 본문 여러 rc 대상은 글 한 번, db · rc 섞기, low 는 깨우지 않음 줄
- B51  transport: conf/transport 가장 긴 접두 · 지정 · 자동(세션 기록 → db, 범위 안 → db, 둘 다 아님 → 거절 + rc 안내),
       받는 쪽 훅이 rc 글을 일(rc_in, 가져감)로 넣고 한 줄(≤300자, 같은 글 두 번 안 넣음), `task put --from-message`
       (표준입력 · transcript), done · fail · ask 가 한 줄 보고(≤200자)를 내고 이 DB 의 끝남 줄은 안 냄,
       보낸 쪽 훅이 한 줄 보고를 rc 일에 적음(끝 · 실패 · 질문), rc 글 안의 task#N 은 이 DB 의 신호로 보지 않음
- B52  배달원: urgent 바로 · normal 120초 묶음 · low 안 깨움, 몰입 중인 방은 안 깨움(urgent 면 허브에 대기 한 줄),
       열린 세션 없는 방은 쌓기만, 끝남 묶음 알림(묶음 다 끝남 · 10분 · 실패 바로), 허브가 일하면 안 넣음,
       다시 시작하면 안 배달된 것부터 · 깨운 것은 다시 안 깨움, 범위 잠금 · path 잠금, 깨운 입력에 훅이 본문을 붙임,
       명령 틀 인용, 깨울곳 · 명령 없으면 쌓기만
- B5   memdb health 에 배달원 박동 · 안 배달된 일 · 가장 오래 기다린 일
- B56  훅(UserPromptSubmit) rc 글 · 배달원 입력 < 2초, exit 0
실행: MEMDB_TEST_ADMIN_DSN="host=<소켓 폴더> dbname=postgres" python3 tests/test_rc_dispatch.py -v
시험 DB · 임시 폴더는 test_memdb 의 것(이 모듈이 만들고 지운다). 깨우기는 파일에 적는 가짜 명령(MEMDB_WAKE_CMD)으로만
한다. 배달원을 상주로 띄우지 않는다(--once).
"""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import test_memdb as T  # noqa: E402

sys.path.insert(0, T.LIB)
import memdb_core as mc  # noqa: E402
import memdb_dispatch as md  # noqa: E402

XH = T.HOOK_PATH + '.c13b'          # ws.proj.memdbtest_tmp.c13b — 기본 범위(ws.proj 아래 전부)
XC = T.CLI_PATH + '.c13b'           # ws.memdbtest_tmp.c13b
HUB = XH + '.hub'
R1, R2, R3 = XH + '.r1', XH + '.r2', XH + '.r3'
DEV = XC + '.dev'                   # 다른 기기(conf/transport 에서 rc)
SCOPE = XH
TR = WT = WLOG = None
ENV = None

TAG = 'c13b'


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
    T.q("delete from mem.hook_events where session_id like 'memdbtest-c13b-%%'")
    T.q("delete from mem.sessions where session_id like 'memdbtest-c13b-%%'")


def setUpModule():
    global TR, WT, WLOG, ENV
    T.setUpModule()
    cleanup()
    TR = os.path.join(T.SCR, 'c13b_transport')
    with open(TR, 'w') as f:
        f.write(f'# 시험\n{XC} db\n{DEV} rc bridge:dev\n{XH}.far.* rc\n')
    WT = os.path.join(T.SCR, 'c13b_wake_targets')
    with open(WT, 'w') as f:
        f.write(f'{R1} pane-r1\n{R2} pane r2\n{HUB} pane-hub\n')
    WLOG = os.path.join(T.SCR, 'c13b_wake.log')
    ENV = _kit_env([HUB, R1, R2, R3], {'MEMDB_TRANSPORT_FILE': TR, 'MEMDB_WAKE_TARGETS': WT})
    os.environ['MEMDB_TRANSPORT_FILE'] = TR          # 이 프로세스의 memdb_core 도 같은 설정을


def tearDownModule():
    T.tearDownModule()


def sid(tag):
    return T.new_sid('c13b' + tag).replace('memdbtest-c13b', 'memdbtest-c13b-', 1)


def session(path, tag, event='Stop', ago_s=0):
    s = sid(tag)
    T.q("""insert into mem.sessions(session_id, path, cwd, last_seen_at, last_event, last_event_at)
           values (%s, %s::ltree, %s, now(), %s, now() - make_interval(secs => %s))""",
        (s, path, T.CWD_PROJ, event, ago_s))
    return s


def hook(s, ev, **kw):
    rc, out, el = T.run_hook({'session_id': s, 'cwd': T.CWD_PROJ, 'hook_event_name': ev, **kw}, env=ENV)
    ctx = ''
    if out.strip():
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
    return rc, ctx, el


def cli(*args, stdin=None, env=None):
    e = dict(ENV)
    e.update(env or {})
    return T.memdb(*args, stdin=stdin, env=e)


def put(*args, stdin=None, frm=HUB, env=None):
    return cli('task', 'put', '--path', frm, *args, stdin=stdin, env=env)


def tids(out):
    return [int(x) for x in re.findall(r'^task#(\d+) ', out, re.M)]


def xs(body, frm='uds:/tmp/memdbtest-c13b-hub.sock'):
    return ('Another Claude session sent a message:\n<cross-session-message from="' + frm
            + '" from-name="시험" from-mode="prompting">\n' + body + '\n</cross-session-message>')


def task(tid):
    r = T.q("""select status, transport, priority, from_path::text, to_path::text, note_id, ext_ref, reply_to, result,
                      question, reported_at, woken_at, waited_at, wait_reported_at, delivered_at, todo_id, batch_id
                 from mem.tasks where id = %s""", (tid,))
    keys = ('status', 'transport', 'priority', 'from', 'to', 'note', 'ext_ref', 'reply_to', 'result', 'question',
            'reported_at', 'woken_at', 'waited_at', 'wait_reported_at', 'delivered_at', 'todo_id', 'batch_id')
    return dict(zip(keys, r[0])) if r else None


# ---------------------------------------------------------------- 48 (rc 압축 글)

class B48_RcPut(unittest.TestCase):

    def test_rc_compressed(self):
        S = T.SECRETS
        long_body = '# 지시 머리\n' + '\n'.join(f'- 요점 {i}: ' + '설명 ' * 20 for i in range(40)) + '\n\n\n' \
            + '본문 문단 ' * 300 + '\n' + S['password'][0]
        rc, out, err = put('--to', DEV, '--title', 'B48 rc 일', stdin=long_body)
        self.assertEqual(rc, 0, err)
        tid = tids(out)[0]
        t = task(tid)
        self.assertEqual((t['transport'], t['status'], t['to']), ('rc', 'open', DEV))
        self.assertIn('SendMessage to=bridge:dev', out)
        self.assertEqual(t['reply_to'], 'bridge:dev', '보낸 주소를 적어 둠 — 보고는 이 주소에서 온 것만')
        lines = out.split('\n')
        i = next(k for k, ln in enumerate(lines) if ln.startswith('[task#'))
        j = lines.index('---', i)
        msg = '\n'.join(lines[i:j])
        self.assertLessEqual(len(msg), 1500)
        self.assertTrue(msg.startswith(f'[task#{tid} {HUB} · B48 rc 일 · note#{t["note"]}]'), msg[:120])
        self.assertIn(f'note#{t["note"]})', msg.splitlines()[-1], '줄였으면 끝에 원본 note')
        self.assertIn('요점만', msg)
        self.assertNotIn('\n\n', msg)
        self.assertNotIn(S['password'][1], out)
        self.assertEqual(T.secret_hits_in_db([S['password'][1]]), [])
        h = mc.parse_rc_task(msg)
        self.assertEqual((h['id'], h['from'], h['title'], h['note']), (tid, HUB, 'B48 rc 일', t['note']))

    def test_rc_max_option_and_short(self):
        rc, out, err = put('--to', DEV, '--title', 'B48 짧음', stdin='짧은 본문\n\n둘째   줄   ')
        self.assertEqual(rc, 0, err)
        tid = tids(out)[0]
        self.assertIn(f'[task#{tid} {HUB} · B48 짧음 · note#', out)
        self.assertIn('짧은 본문\n둘째 줄\n---', out)
        self.assertNotIn('요점만', out)
        rc, out, err = put('--to', DEV, '--title', 'B48 상한', '--rc-max', '300', stdin='가' * 2000)
        msg = out.split('\n', 1)[1].split('\n---')[0]
        self.assertLessEqual(len(msg), 300)

    def test_multi_rc_same_body_and_mixed(self):
        rc, out, err = put('--to', f'{R1},{DEV},{XH}.far.x', '--title', 'B48 섞기', stdin='같은 본문 B48mix')
        self.assertEqual(rc, 0, err)
        ids = tids(out)
        self.assertEqual(len(ids), 3, out)
        self.assertEqual(out.count('같은 본문 B48mix'), 1, '같은 본문은 글 한 번')
        rows = {r[0]: r[1] for r in T.q('select to_path::text, transport from mem.tasks where id = any(%s)', (ids,))}
        self.assertEqual(rows, {R1: 'db', DEV: 'rc', XH + '.far.x': 'rc'})
        self.assertRegex(out, rf'task#\d+ → {re.escape(XH)}\.far\.x · rc — task#\d+ 의 글에서 첫 줄만 \[task#')
        self.assertEqual(len({r[0] for r in T.q('select batch_id from mem.tasks where id = any(%s)', (ids,))}), 1)

    def test_low_and_priority(self):
        rc, out, err = put('--to', R3, '--title', 'B48 low', '--priority', 'low', stdin='b')
        self.assertEqual(rc, 0, err)
        self.assertIn('low — 깨우지 않음', out)
        t = task(tids(out)[0])
        self.assertEqual(t['priority'], 'low')
        rc, out, err = put('--to', R3, '--title', 'B48 urgent', '--urgent', stdin='b')
        self.assertEqual(task(tids(out)[0])['priority'], 'urgent')
        ln = json.dumps({'to': R3, 'title': 'B48 batch low', 'priority': 'low'}, ensure_ascii=False)
        ln2 = json.dumps({'to': DEV, 'title': 'B48 batch rc', 'body': '배치 rc 본문'}, ensure_ascii=False)
        rc, out, err = put('--batch', '-', stdin=ln + '\n' + ln2 + '\n')
        self.assertEqual(rc, 0, err)
        ids = tids(out)
        self.assertEqual([task(i)['priority'] for i in ids], ['low', 'normal'])
        self.assertEqual(task(ids[1])['transport'], 'rc')
        self.assertIn('배치 rc 본문', out)


# ---------------------------------------------------------------- 51 (transport · rc 받기 · 보고)

class B51_Transport(unittest.TestCase):

    def test_transport_for(self):
        conn = mc.connect()
        try:
            rules = mc.read_transport(TR)
            self.assertEqual(rules[0][0].count('.'), max(p.count('.') for p, _m, _a in rules), '긴 접두 먼저')
            self.assertEqual(mc.transport_for(conn, DEV, rules=rules)[:1], ('rc',))
            self.assertEqual(mc.transport_for(conn, DEV + '.sub', rules=rules)[0], 'rc')
            self.assertEqual(mc.transport_for(conn, XC + '.other', rules=rules)[0], 'db')
            self.assertEqual(mc.transport_for(conn, XH + '.far.a', rules=rules)[0], 'rc')
            self.assertEqual(mc.transport_for(conn, DEV, forced='db', rules=rules)[0], 'db')
            self.assertEqual(mc.transport_for(conn, R1, rules=[])[0], 'db', '범위 안(주입 스위치) → db')
            unk = XH + '.unknown_room'
            self.assertIsNone(mc.transport_for(conn, unk, rules=[])[0])
            s = session(unk, 'rec')
            self.assertEqual(mc.transport_for(conn, unk, rules=[])[:2], ('db', '자동(세션 기록 있음)'))
            T.q('delete from mem.sessions where session_id = %s', (s,))
        finally:
            conn.close()

    def test_cli_reject_and_rc_hint(self):
        bad = XH + '.typo_b51'
        rc, out, err = put('--to', bad, '--title', 'B51 거절', stdin='b')
        self.assertEqual(rc, 1, out)
        # kit 시험의 기본 범위는 ws.proj 아래 전부라 이 path 는 「범위 밖」이 아니라 「/** 아래지만 폴더 · 세션 없음(오타?)」로 거절된다
        self.assertRegex(err, r'범위 밖|오타\?')
        self.assertIn('--transport rc', err)
        rc, out, err = put('--to', bad, '--title', 'B51 rc 지정', '--transport', 'rc', stdin='b')
        self.assertEqual(rc, 0, err)
        self.assertEqual(task(tids(out)[0])['transport'], 'rc')

    def _receive(self, s, path, ext_id, title='B51 받은 일', body='B51 받은 본문 줄', frm='uds:/tmp/memdbtest-c13b-hub.sock'):
        prompt = xs(f'[task#{ext_id} {HUB} · {title} · note#77]\n{body}', frm)
        return hook(s, 'UserPromptSubmit', prompt=prompt)

    def test_hook_receive_done_report(self):
        s = session(R2, 'rcv')
        rc, ctx, el = self._receive(s, R2, 900001)
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        m = re.search(r'\[memdb rc 일 task#(\d+) 넣음', ctx)
        self.assertTrue(m, ctx)
        self.assertLessEqual(len(ctx), mc.TASK_LINE_MAX)
        self.assertIn('[task#900001 끝 — 결과 한 줄]', ctx)
        self.assertIn('to=uds:/tmp/memdbtest-c13b-hub.sock', ctx)
        tid = int(m.group(1))
        t = task(tid)
        self.assertEqual((t['status'], t['transport'], t['from'], t['to']), ('taken', 'rc_in', HUB, R2))
        self.assertIsNotNone(t['todo_id'])
        self.assertIn('B51 받은 본문 줄', T.q('select body from mem.notes where id = %s', (t['note'],))[0][0])
        todo = T.q('select title, status from mem.items where id = %s', (t['todo_id'],))[0]
        self.assertEqual(todo[1], 'open')
        self.assertIn(f'task#{tid} 진행 중', todo[0])
        # 같은 글 두 번 → 안 넣음 · 줄 없음
        rc, ctx2, _el = self._receive(s, R2, 900001)
        self.assertNotIn('rc 일', ctx2)
        self.assertEqual(T.q("select count(*) from mem.tasks where ext_ref like %s", ('%|900001',))[0][0], 1)
        # done → 한 줄 보고, 이 DB 의 보낸 path(HUB) 끝남 줄은 안 냄
        rc, out, err = cli('task', 'done', str(tid), '--result', '다 했음 B51', env={'CLAUDE_SESSION_ID': s})
        self.assertEqual(rc, 0, err)
        rep = out.strip().splitlines()[-1]
        self.assertEqual(rep, '[task#900001 끝 — 다 했음 B51]')
        self.assertIn('to=uds:/tmp/memdbtest-c13b-hub.sock', out)
        t = task(tid)
        self.assertEqual(t['status'], 'done')
        self.assertIsNotNone(t['reported_at'])
        self.assertEqual(T.q('select status from mem.items where id = %s', (t['todo_id'],))[0][0], 'done')
        hs = session(HUB, 'hubline')
        _rc, hctx, _ = hook(hs, 'UserPromptSubmit', prompt='보통 입력')
        self.assertNotIn(f'task#{tid}', hctx)
        # 긴 결과는 note 로 · 보고 줄은 ≤ 200
        rc, ctx, _el = self._receive(s, R2, 900002)
        tid2 = int(re.search(r'task#(\d+) 넣음', ctx).group(1))
        rc, out, err = cli('task', 'fail', str(tid2), '--result', '이유 ' * 200, env={'CLAUDE_SESSION_ID': s})
        rep = out.strip().splitlines()[-1]
        self.assertTrue(rep.startswith('[task#900002 실패 — '), rep)
        self.assertLessEqual(len(rep), mc.RC_REPORT_MAX)
        rc, ctx, _el = self._receive(s, R2, 900003)
        tid3 = int(re.search(r'task#(\d+) 넣음', ctx).group(1))
        rc, out, err = cli('task', 'ask', str(tid3), '어느', '쪽?', env={'CLAUDE_SESSION_ID': s})
        self.assertEqual(out.strip().splitlines()[-1], '[task#900003 질문 — 어느 쪽?]')
        self.assertIsNotNone(task(tid3)['reported_at'], 'rc_in 질문은 이 DB 의 보낸 path 줄로 내지 않음')

    def test_rc_ids_not_local_signal(self):
        """rc 글 머리의 task#N 이 이 DB 의 다른 일 번호와 같아도 그 일을 붙이거나 가져가지 않는다."""
        rc, out, err = put('--to', R3, '--title', 'B51 지역 일', stdin='지역 본문 B51loc')
        local = tids(out)[0]
        s = session(R3, 'nolocal')
        rc, ctx, _el = hook(s, 'UserPromptSubmit', prompt=xs(f'[task#{local} {HUB}.remote · 원격 일 · note#5]\n원격 본문'))
        self.assertNotIn('B51loc', ctx)
        self.assertIn('[memdb rc 일 task#', ctx)
        self.assertEqual(task(local)['status'], 'open')
        # 보고 줄 안의 번호도
        rc, ctx, _el = hook(s, 'UserPromptSubmit', prompt=xs(f'[task#{local} 끝 — 원격 결과]'))
        self.assertNotIn('B51loc', ctx)
        self.assertEqual(task(local)['status'], 'open', 'rc 가 아닌 일에는 보고를 적지 않는다')

    def test_hub_applies_report(self):
        rc, out, err = put('--to', DEV, '--title', 'B51 보고 받기', stdin='본문')
        t1 = tids(out)[0]
        rc, out, err = put('--to', DEV, '--title', 'B51 질문 받기', stdin='본문')
        t2 = tids(out)[0]
        hs = session(HUB, 'hubrep')
        rc, ctx, el = hook(hs, 'UserPromptSubmit',
                           prompt=xs(f'[task#{t1} 끝 — 원격에서 다 함]\n[task#{t2} 질문 — 어디에?]', frm='bridge:dev'))
        self.assertEqual(rc, 0)
        self.assertEqual(ctx.strip(), '', '보고 메시지는 이미 문맥에 있다 — 덧붙이지 않음')
        a, b = task(t1), task(t2)
        self.assertEqual((a['status'], a['result']), ('done', '원격에서 다 함'))
        self.assertIsNotNone(a['reported_at'])
        self.assertEqual((b['status'], b['question']), ('open', '어디에?'))
        ok, note, _ms = T.last_event(hs, 'UserPromptSubmit')
        self.assertIn(f'task#{t1}:done', note)
        # 다음 입력에 끝남 줄이 또 나오지 않음
        _rc, ctx2, _ = hook(hs, 'UserPromptSubmit', prompt='보통 입력')
        self.assertNotIn(f'task#{t1}', ctx2)

    def test_from_message_stdin_and_transcript(self):
        s = sid('fm')
        tp = os.path.join(T.SCR, 'c13b_fm.jsonl')
        msg = xs(f'[task#900010 {HUB} · B51 transcript 일]\ntranscript 본문 B51tp', frm='bridge:hub2')
        with open(tp, 'w') as f:
            f.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '앞 입력'}}) + '\n')
            f.write(json.dumps({'type': 'queue-operation', 'operation': 'enqueue', 'content': msg},
                               ensure_ascii=False) + '\n')
        T.q("""insert into mem.sessions(session_id, path, cwd, transcript, last_seen_at) values (%s, %s::ltree, %s, %s, now())""",
            (s, R1, T.CWD_PROJ, tp))
        rc, out, err = cli('task', 'put', '--from-message', env={'CLAUDE_SESSION_ID': s})
        self.assertEqual(rc, 0, err)
        self.assertIn('[task#900010 끝 — 결과 한 줄]', out)
        self.assertIn('to=bridge:hub2', out)
        tid = int(re.search(r'task#(\d+) 넣음', out).group(1))
        self.assertEqual((task(tid)['to'], task(tid)['status']), (R1, 'taken'))
        rc, out, err = cli('task', 'put', '--from-message', env={'CLAUDE_SESSION_ID': s})
        self.assertIn('이미 있음', out)
        # 표준입력(머리만 있는 글)
        rc, out, err = cli('task', 'put', '--from-message', '-', '--path', R1,
                           stdin=f'[task#900011 {HUB} · B51 표준입력]\n본문 B51stdin\n')
        self.assertEqual(rc, 0, err)
        self.assertIn('[task#900011 끝 — 결과 한 줄]', out)
        rc, out, err = cli('task', 'put', '--from-message', '-', '--path', R1, stdin='머리 없는 글\n')
        self.assertEqual(rc, 1)
        self.assertIn('rc 머리', err)


class B51s_ReportSender(unittest.TestCase):
    """12-17 검토 결함: 한 줄 보고는 그 rc 일을 보낸 곳(reply_to — conf/transport 주소, 없으면 보낸 쪽 transcript 의
    SendMessage 받는 주소)에서 온 것만 적는다. 관계없는 주소 · 주소 없는 글은 적지 않고 한 줄로 알린다."""

    def test_addressed_by_conf(self):
        rc, out, err = put('--to', DEV, '--title', 'B51s 주소 있음', stdin='본문')
        t1 = tids(out)[0]
        rc, out, err = put('--to', DEV, '--title', 'B51s 질문', stdin='본문')
        t2 = tids(out)[0]
        self.assertEqual(task(t1)['reply_to'], 'bridge:dev')
        hs = session(HUB, 'snd1')
        # 관계없는 주소(같은 기기의 다른 세션 · 다른 bridge) — 안 적음, 한 줄로 알림
        for frm in ('uds:/tmp/memdbtest-c13b-other.sock', 'bridge:devx'):
            rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 엉뚱한 곳 {frm}]\n'
                                                                  f'[task#{t2} 질문 — 엉뚱한 질문]', frm=frm))
            self.assertEqual(rc, 0)
            self.assertEqual((task(t1)['status'], task(t1)['result'], task(t1)['reported_at']), ('open', None, None))
            self.assertIsNone(task(t2)['question'])
            self.assertIn(f'[memdb rc 보고 task#{t1} 안 적음 — 보낸 주소 {frm}', ctx)
            self.assertIn(f'memdb task set {t1} done', ctx)
            self.assertIn(f'task#{t2} 안 적음', ctx)
        # 표준입력의 맨 글(보낸 주소 없음) — 안 적음
        rc, out, err = cli('task', 'put', '--from-message', '-', '--path', HUB, stdin=f'[task#{t1} 끝 — 주소 없음]\n')
        self.assertEqual(rc, 0, err)
        self.assertIn('보낸 주소 없음', out)
        self.assertEqual(task(t1)['status'], 'open')
        # 맞는 주소 — 적음(질문도)
        rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 맞는 곳]\n[task#{t2} 질문 — 어디?]',
                                                              frm='bridge:dev'))
        self.assertEqual(ctx.strip(), '')
        self.assertEqual((task(t1)['status'], task(t1)['result']), ('done', '맞는 곳'))
        self.assertEqual(task(t2)['question'], '어디?')
        # 끝난 뒤 다른 주소에서 같은 번호 — 조용히 건너뜀(알림 줄도 없음)
        rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 실패 — 뒤늦게]', frm='bridge:devx'))
        self.assertEqual(ctx.strip(), '')
        self.assertEqual(task(t1)['status'], 'done')

    def test_unaddressed_uses_sent_message(self):
        """conf/transport 에 주소가 없는 rc 일({XH}.far.*) — 보낸 쪽 transcript 의 SendMessage 받는 주소로 가린다."""
        far = XH + '.far.b51s'
        rc, out, err = put('--to', far, '--title', 'B51s 주소 없음', stdin='본문')
        self.assertEqual(rc, 0, err)
        t1 = tids(out)[0]
        self.assertEqual(task(t1)['transport'], 'rc')
        self.assertIsNone(task(t1)['reply_to'])
        hs = sid('snd2')
        tp = os.path.join(T.SCR, 'c13b_snd2.jsonl')
        with open(tp, 'w') as f:
            f.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '보내 줘'}}) + '\n')
        T.q("""insert into mem.sessions(session_id, path, cwd, transcript, last_seen_at, last_event, last_event_at)
               values (%s, %s::ltree, %s, %s, now(), 'Stop', now())""", (hs, HUB, T.CWD_PROJ, tp))
        # 보낸 기록이 없으면 — 어느 주소든 안 적음(보낸 곳 모름)
        rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 모름]', frm='bridge:far'))
        self.assertEqual(task(t1)['status'], 'open')
        self.assertIn('보낸 곳 모름', ctx)
        # transcript 에 그 일을 보낸 SendMessage(to=bridge:far)가 생김
        conn = mc.connect()
        try:
            msg = mc.rc_message(conn, t1)
        finally:
            conn.close()
        with open(tp, 'a') as f:
            f.write(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'tu1', 'name': 'SendMessage', 'input': {'to': 'bridge:far', 'message': msg}}]}},
                ensure_ascii=False) + '\n')
        rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 엉뚱]', frm='bridge:other'))
        self.assertEqual(task(t1)['status'], 'open')
        self.assertEqual(task(t1)['reply_to'], 'bridge:far', '찾은 보낸 주소를 적어 둠')
        rc, ctx, _el = hook(hs, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 먼 곳 다 함]', frm='bridge:far'))
        self.assertEqual(rc, 0)
        self.assertEqual((task(t1)['status'], task(t1)['result']), ('done', '먼 곳 다 함'))

    def test_sent_recorded_at_stop(self):
        """12-17 검토 결함(memdb-14): 주소 없는 rc 일을 보낸 세션이 /clear 된 뒤(같은 pid 의 새 세션)에도 맞는 주소의
        보고를 적는다 — 보낸 세션의 Stop 추출이 rc 머리 SendMessage 의 주소를 reply_to 에 적어 둔다. 다시 보냈으면
        마지막 주소, conf/transport 주소가 있는 일 · 머리의 보낸곳이 다른 일은 그대로."""
        far = XH + '.far.b51u'
        rc, out, err = put('--to', far, '--title', 'B51u 주소 없음', stdin='본문 u1')
        t1 = tids(out)[0]
        rc, out, err = put('--to', DEV, '--title', 'B51u 주소 있음', stdin='본문 u2')
        t2 = tids(out)[0]
        rc, out, err = put('--to', far, '--title', 'B51u 다른 보낸곳', stdin='본문 u3')
        t3 = tids(out)[0]
        self.assertIsNone(task(t1)['reply_to'])
        conn = mc.connect()
        try:
            m1, m2, m3 = (mc.rc_message(conn, t) for t in (t1, t2, t3))
        finally:
            conn.close()
        m3 = m3.replace(f'[task#{t3} {HUB} ·', f'[task#{t3} {HUB}.zz ·', 1)   # 남이 보낸 머리를 옮겨 보냄

        def send(to, msg):
            return json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'tu', 'name': 'SendMessage', 'input': {'to': to, 'message': msg}}]}},
                ensure_ascii=False) + '\n'
        sa = sid('snd3a')
        tpa = os.path.join(T.SCR, 'c13b_snd3a.jsonl')
        with open(tpa, 'w') as f:
            f.write(send('bridge:wrong', m1) + send('bridge:far', m1) + send('bridge:x', m2) + send('bridge:y', m3))
        T.q("""insert into mem.sessions(session_id, path, cwd, last_seen_at, last_event, last_event_at)
               values (%s, %s::ltree, %s, now(), 'UserPromptSubmit', now())""", (sa, HUB, T.CWD_PROJ))
        rc, ctx, _el = hook(sa, 'Stop', transcript_path=tpa)
        self.assertEqual(rc, 0)
        self.assertEqual(task(t1)['reply_to'], 'bridge:far', '다시 보낸 마지막 주소')
        self.assertEqual(task(t2)['reply_to'], 'bridge:dev', 'conf/transport 주소는 그대로')
        self.assertIsNone(task(t3)['reply_to'], '머리의 보낸곳이 그 일의 from_path 가 아님')
        # /clear 뒤 새 세션(보낸 기록이 transcript 에 없음) — 맞는 주소만 적음
        sb = sid('snd3b')
        tpb = os.path.join(T.SCR, 'c13b_snd3b.jsonl')
        with open(tpb, 'w') as f:
            f.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '이어서'}}) + '\n')
        T.q("""insert into mem.sessions(session_id, path, cwd, transcript, last_seen_at, last_event, last_event_at)
               values (%s, %s::ltree, %s, %s, now(), 'Stop', now())""", (sb, HUB, T.CWD_PROJ, tpb))
        rc, ctx, _el = hook(sb, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — 엉뚱]', frm='bridge:wrong'))
        self.assertEqual(task(t1)['status'], 'open')
        self.assertIn(f'task#{t1} 안 적음', ctx)
        rc, ctx, _el = hook(sb, 'UserPromptSubmit', prompt=xs(f'[task#{t1} 끝 — clear 뒤 다 함]', frm='bridge:far'))
        self.assertEqual(rc, 0)
        self.assertEqual(ctx.strip(), '')
        self.assertEqual((task(t1)['status'], task(t1)['result']), ('done', 'clear 뒤 다 함'))


class B51t_TargetFolder(unittest.TestCase):
    """12-17 검토 결함: memdb_roots 의 /** 아래 path 는 폴더(또는 이 DB 의 세션 기록)가 있어야 받는 곳으로 본다."""

    def setUp(self):
        self.root = os.path.join(T.SCR, 'b51t_root')
        os.makedirs(os.path.join(self.root, 'room-a', 'sub'), exist_ok=True)
        self.rf = os.path.join(T.SCR, 'b51t_roots')
        with open(self.rf, 'w') as f:
            f.write(f'# 시험\n{self.root}/**\n')
        self.lt = mc.dir_to_ltree(self.root)

    def tearDown(self):
        T.q('delete from mem.tasks where to_path <@ %s::ltree', (self.lt,))
        T.q("delete from mem.sessions where session_id like 'memdbtest-c13b-%%' and path <@ %s::ltree", (self.lt,))

    def test_problem_function(self):
        roots = mc.read_roots(self.rf)
        room = mc.dir_to_ltree(os.path.join(self.root, 'room-a'))
        self.assertIsNone(mc.task_target_problem(self.lt, roots=roots), '줄 폴더 자신')
        self.assertIsNone(mc.task_target_problem(room, roots=roots), '있는 폴더')
        self.assertIsNone(mc.task_target_problem(room + '.sub', roots=roots))
        typo = self.lt + '.room_typo'
        why = mc.task_target_problem(typo, roots=roots)
        self.assertIsNotNone(why, '폴더 없는 오타')
        self.assertIn('오타', why)
        exact = roots + [('시험', os.path.join(self.root, 'room_typo'), False)]
        self.assertIsNone(mc.task_target_problem(typo, roots=exact), '범위 파일에 정확히 적힌 줄이면 받음')
        conn = mc.connect()
        try:
            self.assertIsNotNone(mc.task_target_problem(typo, roots=roots, conn=conn))
            session(typo, 'b51t')
            self.assertIsNone(mc.task_target_problem(typo, roots=roots, conn=conn), '세션 기록이 있으면 받음')
        finally:
            conn.close()

    def test_cli_refuses_typo_force_ok(self):
        env = {'MEMDB_ROOTS_FILE': self.rf}
        typo = self.lt + '.room_typo2'
        rc, out, err = put('--to', typo, '--title', 'B51t 오타', stdin='b', env=env)
        self.assertEqual(rc, 1, out)
        self.assertIn('--force', err)
        self.assertIn('오타', err)
        self.assertEqual(T.q('select count(*) from mem.tasks where to_path = %s::ltree', (typo,))[0][0], 0)
        room = mc.dir_to_ltree(os.path.join(self.root, 'room-a'))
        rc, out, err = put('--to', room, '--title', 'B51t 있는 폴더', stdin='b', env=env)
        self.assertEqual(rc, 0, err)
        rc, out, err = put('--to', typo, '--title', 'B51t 강제', '--force', stdin='b', env=env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(T.q('select count(*) from mem.tasks where to_path = %s::ltree', (typo,))[0][0], 1)


# ---------------------------------------------------------------- 52 (배달원)

class FakeClock:
    def __init__(self):
        self.t = dt.datetime.now(dt.timezone.utc)

    def __call__(self):
        return self.t

    def add(self, s):
        self.t += dt.timedelta(seconds=s)


def wake_cmd():
    return f"printf '%s|%s\\n' {{target}} {{text}} >> {WLOG}"


def wake_lines():
    if not os.path.exists(WLOG):
        return []
    with open(WLOG) as f:
        return f.read().splitlines()


class B52_Dispatcher(unittest.TestCase):

    def setUp(self):
        for p in (R1, R2, HUB, XH + '.none'):
            T.q('delete from mem.tasks where to_path = %s::ltree or from_path = %s::ltree', (p, p))
        T.q("delete from mem.sessions where session_id like 'memdbtest-c13b-%%' and path <@ %s::ltree", (XH,))
        T.q('delete from mem.meta where key in (%s, %s)', (mc.DISPATCH_HB_KEY, mc.dispatch_hb_key(SCOPE)))    # 앞 시험의 박동이 put 출력을 바꾸지 않게
        if os.path.exists(WLOG):
            os.remove(WLOG)
        self.conn = mc.connect()
        self.clock = FakeClock()
        self.d = md.Dispatcher(self.conn, scope=SCOPE, wake_cmd=wake_cmd(), targets=mc.read_wake_targets(WT),
                               now=self.clock)
        self.sr1 = session(R1, 'dsp1', 'Stop')
        self.shub = session(HUB, 'dsph', 'Stop')

    def tearDown(self):
        self.conn.close()

    def put(self, to, title, *extra):
        rc, out, err = put('--to', to, '--title', title, *extra, stdin=title + ' 본문')
        self.assertEqual(rc, 0, err)
        return tids(out)

    def test_priority_batching(self):
        n1 = self.put(R1, 'B52 normal 1')[0]
        lo = self.put(R1, 'B52 low', '--priority', 'low')[0]
        self.assertEqual(self.d.tick(), [], 'normal 은 120초 묶음 전에는 안 깨움')
        n2 = self.put(R1, 'B52 normal 2')[0]
        self.clock.add(125)
        acts = self.d.tick()
        self.assertEqual(len(wake_lines()), 1, acts)
        self.assertEqual(wake_lines()[0], f'pane-r1|[memdb 일 2건 — task#{n1} task#{n2}]', '묶어서 한 번')
        self.assertIsNotNone(task(n1)['woken_at'])
        self.assertIsNone(task(lo)['woken_at'], 'low 는 안 깨움')
        self.assertEqual(self.d.tick(), [], '깨운 것은 다시 안 깨움')
        u = self.put(R1, 'B52 urgent', '--urgent')[0]
        self.d.tick()
        self.assertEqual(wake_lines()[-1], f'pane-r1|[memdb 일 1건 — task#{u}]', 'urgent 바로')
        # REWAKE 뒤 아직 안 배달됐으면 다시
        self.clock.add(md.REWAKE_S + 1)
        self.d.tick()
        self.assertIn(f'task#{n1}', wake_lines()[-1])

    def test_busy_room_urgent_waits(self):
        T.q("update mem.sessions set last_event = 'UserPromptSubmit', last_event_at = now() where session_id = %s",
            (self.sr1,))
        u = self.put(R1, 'B52 몰입 urgent', '--urgent')[0]
        acts = self.d.tick()
        self.assertTrue(any('몰입 중' in a for a in acts), acts)
        self.assertFalse(any(ln.startswith('pane-r1') for ln in wake_lines()), '몰입 중인 방은 안 깨움')
        self.assertIsNotNone(task(u)['waited_at'])
        hub = [ln for ln in wake_lines() if ln.startswith('pane-hub')]
        self.assertEqual(len(hub), 1, wake_lines())
        self.assertIn(f'task#{u} 대기', hub[0])
        self.assertIsNotNone(task(u)['wait_reported_at'])
        self.d.tick()
        self.assertEqual(len([ln for ln in wake_lines() if ln.startswith('pane-hub')]), 1, '대기는 한 번만')

    def test_waited_line_on_hub_next_input(self):
        """허브 깨울곳이 없으면 대기 줄은 허브의 다음 입력 훅 한 줄로."""
        T.q("update mem.sessions set last_event = 'UserPromptSubmit', last_event_at = now() where session_id = %s",
            (self.sr1,))
        d = md.Dispatcher(self.conn, scope=SCOPE, wake_cmd=wake_cmd(), targets={R1: 'pane-r1'}, now=self.clock)
        u = self.put(R1, 'B52 대기 줄', '--urgent')[0]
        d.tick()
        _rc, ctx, _el = hook(self.shub, 'UserPromptSubmit', prompt='허브 다음 입력')
        self.assertIn(f'task#{u} 대기', ctx)
        self.assertIsNotNone(task(u)['wait_reported_at'])

    def test_no_session_or_target_accumulates(self):
        none = XH + '.none'
        t = self.put(none, 'B52 세션 없음', '--urgent', '--force')[0]
        r2 = self.put(R2, 'B52 세션 없음 r2', '--urgent')[0]
        self.d.tick()
        self.assertEqual(wake_lines(), [])
        self.assertIsNone(task(t)['woken_at'])
        self.assertIsNone(task(r2)['woken_at'])
        d = md.Dispatcher(self.conn, scope=SCOPE, wake_cmd='', targets=mc.read_wake_targets(WT), now=self.clock)
        self.put(R1, 'B52 명령 없음', '--urgent')
        d.tick()
        self.assertEqual(wake_lines(), [], '명령 틀이 없으면 쌓기만')

    def test_hub_done_batches(self):
        a, b = self.put(f'{R1},{R2}', 'B52 묶음')
        c = self.put(R1, 'B52 따로')[0]
        for tid in (a, c):
            T.q("update mem.tasks set status = 'done', result = 'ok', finished_at = now() where id = %s", (tid,))
        self.d.notify_hubs()
        hub = [ln for ln in wake_lines() if ln.startswith('pane-hub')]
        self.assertEqual(len(hub), 1, '묶음 c(혼자)는 다 끝남 → 알림 — a 도 함께 실림')
        self.assertIn(f'task#{c} done', hub[0])
        before = len(hub)
        T.q("update mem.tasks set status = 'done', result = 'ok2', finished_at = now() where id = %s", (b,))
        self.d.notify_hubs()
        hub = [ln for ln in wake_lines() if ln.startswith('pane-hub')]
        self.assertEqual(len(hub), before + 1)
        self.assertIn(f'task#{b} done', hub[-1])
        self.assertIsNotNone(task(b)['reported_at'])
        self.d.notify_hubs()
        self.assertEqual(len([ln for ln in wake_lines() if ln.startswith('pane-hub')]), before + 1, '알린 것은 다시 안 알림')

    def test_hub_partial_batch_waits_then_timer_and_fail(self):
        a, b, c = self.put(f'{R1},{R2},{XH}.none', 'B52 부분', '--force')
        T.q("update mem.tasks set status = 'done', result = 'ok', finished_at = now() where id = %s", (a,))
        self.d.notify_hubs()
        self.assertEqual([ln for ln in wake_lines() if ln.startswith('pane-hub')], [], '묶음 덜 끝남 · 10분 전')
        self.clock.add(md.DONE_EVERY_S + 1)
        self.d.notify_hubs()
        hub = [ln for ln in wake_lines() if ln.startswith('pane-hub')]
        self.assertEqual(len(hub), 1)
        self.assertIn(f'task#{a} done', hub[0])
        T.q("update mem.tasks set status = 'failed', result = '안 됨', finished_at = now() where id = %s", (b,))
        self.clock.t = dt.datetime.now(dt.timezone.utc)
        self.d.notify_hubs()
        hub = [ln for ln in wake_lines() if ln.startswith('pane-hub')]
        self.assertEqual(len(hub), 2, '실패는 바로')
        self.assertIn(f'task#{b} failed', hub[-1])

    def test_busy_hub_not_injected(self):
        T.q("update mem.sessions set last_event = 'UserPromptSubmit', last_event_at = now() where session_id = %s",
            (self.shub,))
        a = self.put(R1, 'B52 허브 일함')[0]
        T.q("update mem.tasks set status = 'failed', result = 'x', finished_at = now() where id = %s", (a,))
        self.d.notify_hubs()
        self.assertEqual([ln for ln in wake_lines() if ln.startswith('pane-hub')], [])
        self.assertIsNone(task(a)['reported_at'], '허브의 다음 입력 훅 한 줄로 남김')

    def test_restart_once_and_scope_lock(self):
        u = self.put(R1, 'B52 재시작', '--urgent')[0]
        env = {'MEMDB_WAKE_CMD': wake_cmd()}
        rc, out, err = cli('dispatch', '--once', '--scope', SCOPE, env=env)
        self.assertEqual(rc, 0, err)
        self.assertIn(f'깨움 task#{u}', out)
        self.assertEqual(wake_lines()[-1], f'pane-r1|[memdb 일 1건 — task#{u}]')
        hb = T.q('select value from mem.meta where key = %s', (mc.dispatch_hb_key(SCOPE),))
        self.assertTrue(hb and 'scope=' + SCOPE in hb[0][0], hb)
        self.assertIn('mode=once', hb[0][0], '--once 박동은 put 이 살아 있는 배달원으로 보지 않게')
        rc, out, err = cli('dispatch', '--once', '--scope', SCOPE, env=env)
        self.assertNotIn(f'task#{u}', out, '다시 시작해도 깨운 것은 안 깨움')
        holder = mc.connect()
        try:
            self.assertTrue(md.try_scope_lock(holder, SCOPE))
            rc, out, err = cli('dispatch', '--once', '--scope', SCOPE, env=env)
            self.assertEqual(rc, 2, out)
            self.assertIn('잠금 못 잡음', out)
        finally:
            holder.close()

    def test_rewake_capped(self):
        """깨웠는데 방이 안 받으면 REWAKE_S 마다 다시 깨우되 WAKE_MAX 번까지만(12-17 — 끝없이 깨우지 않게)."""
        u = self.put(R1, 'B52 깨우기 상한', '--urgent')[0]
        for _ in range(md.WAKE_MAX + 3):
            self.d.tick()
            self.clock.add(md.REWAKE_S + 1)
        mine = [ln for ln in wake_lines() if f'task#{u}' in ln]
        self.assertEqual(len(mine), md.WAKE_MAX, mine)
        self.assertEqual(task(u)['status'], 'open', '상한 뒤에도 일은 그대로(다음 입력 · 세션을 열 때 붙음)')
        self.assertEqual(T.q('select wake_n from mem.tasks where id = %s', (u,))[0][0], md.WAKE_MAX)

    def test_path_lock(self):
        u = self.put(R1, 'B52 path 잠금', '--urgent')[0]
        holder = mc.connect()
        try:
            with holder.cursor() as c:
                c.execute('select pg_advisory_xact_lock(%s, hashtext(%s))', (md.PATH_LOCK_NS, R1))
            acts = self.d.tick()
            self.assertTrue(any('다른 배달원' in a for a in acts), acts)
            self.assertIsNone(task(u)['woken_at'])
        finally:
            holder.rollback()
            holder.close()
        self.d.tick()
        self.assertIsNotNone(task(u)['woken_at'])

    def test_failed_command_retries_later(self):
        d = md.Dispatcher(self.conn, scope=SCOPE, wake_cmd='false', targets=mc.read_wake_targets(WT), now=self.clock)
        u = self.put(R1, 'B52 명령 실패', '--urgent')[0]
        acts = d.tick()
        self.assertTrue(any('실패' in a for a in acts), acts)
        self.assertIsNone(task(u)['woken_at'])
        self.assertEqual(d.tick(), [], '실패한 path 는 잠시 뒤에')

    def test_wake_command_quoting(self):
        cmd = md.wake_command("tmux send-keys -t {target} {text} Enter # {path}", R1, "a b'c", "[memdb 일 1건 — task#1]; rm -rf /")
        self.assertEqual(cmd, "tmux send-keys -t 'a b'\"'\"'c' '[memdb 일 1건 — task#1]; rm -rf /' Enter # " + R1)
        self.assertEqual(mc.read_wake_targets(WT)[R2], 'pane r2', '깨울곳의 공백은 그대로')

    def test_room_hook_attaches_body_on_dispatch_wake(self):
        u = self.put(R1, 'B52 깨운 입력', '--urgent')[0]
        self.d.tick()
        prompt = wake_lines()[-1].split('|', 1)[1]
        rc, ctx, el = hook(self.sr1, 'UserPromptSubmit', prompt=prompt)
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0)
        self.assertIn(f'[memdb 일 task#{u} — from {HUB} · B52 깨운 입력', ctx)
        self.assertIn('B52 깨운 입력 본문', ctx)
        self.assertEqual(task(u)['status'], 'taken')
        ok, note, _ms = T.last_event(self.sr1, 'UserPromptSubmit')
        self.assertNotIn('선주입', note or '')

    def test_put_output_when_dispatcher_alive(self):
        mc_conn = mc.connect()
        try:
            md.Dispatcher(mc_conn, scope=SCOPE, wake_cmd=wake_cmd(), targets=mc.read_wake_targets(WT)).heartbeat(force=True)
        finally:
            mc_conn.close()
        rc, out, err = put('--to', f'{R1},{R2}', '--title', 'B52 배달원 출력', stdin='b')
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        self.assertIn('배달원이 깨움', out)
        self.assertIn('신호 보내지 않음', out)
        T.q('delete from mem.meta where key = %s', (mc.dispatch_hb_key(SCOPE),))


class B5_Health(unittest.TestCase):

    def test_health_line(self):
        rc, out, err = cli('health')
        self.assertEqual(rc, 0, err)
        ln = [x for x in out.splitlines() if x.startswith('배달원:')]
        self.assertEqual(len(ln), 1, out)
        self.assertIn('안 배달된 일', ln[0])
        conn = mc.connect()
        try:
            mc.meta_set(conn, mc.DISPATCH_HB_KEY, 'pid=1 scope=시험 B5')
            put('--to', R3, '--title', 'B5 안 배달', stdin='b')
            h = mc.dispatch_health(conn)
            self.assertIn('마지막 박동', h)
            self.assertIn('scope=시험 B5', h)
            self.assertRegex(h, r'안 배달된 일 \d+건 · 가장 오래 기다린 task#\d+ \d+분')
        finally:
            T.q('delete from mem.meta where key = %s', (mc.DISPATCH_HB_KEY,))
            conn.close()


if __name__ == '__main__':
    unittest.main()
