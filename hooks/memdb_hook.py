#!/usr/bin/env python3
"""memdb 훅 — 세션 기억 DB 와 Claude Code 를 잇는다.

설계: docs/DESIGN.md 4·7·10·11·12·13절. 핵심 함수는 lib/memdb_core.py, 설정은 lib/memdb_config.py.
이벤트는 stdin JSON 의 hook_event_name 으로 가른다.
  SessionStart     sessions 갱신, (주입 대상) memdb state 주입 + last_inject_at, 백업 24시간 넘으면 백그라운드 백업,
                   (12절 3·4) 분리된 백그라운드로 주 1회 위생 보고 · 같은 path 의 덜 뽑힌 세션 따라잡기(기다리지 않음)
  PreCompact       transcript 에서 사람 입력 · 바뀐 파일 · Bash 명령을 raw 로 추출, stdout 으로 요약 지시
                   (+ DB 에 붙으면 「항목 앞에 [트랙] — 이 경로의 트랙: …」 한 줄, 8절 5)
                   (12절 2) 마지막 wrap 뒤 사람 입력이 3개 이상이면 규칙으로 뜻 후보(미확인)를 뽑는다
  PostCompact      compact_summary → memdb_core.apply_blocks(summary + 네 블록 → context · decision · todo · done)
                   블록 줄의 [트랙] 을 읽고, 없으면 sessions.current_topic(최신 wrap --topic)을 기본으로
  UserPromptSubmit (주입 대상) 마지막 주입 뒤 요약이 있었으면 state 주입, 입력에 일감 번호 · 과거를 묻는 말 ·
                   토픽 이름이 있으면 관련 항목 선주입(10절 3, 같은 id 두 번 안 넣음), inbox 알림이 있으면 붙인다,
                   (13절, 0.8.0) 받은 새 일 한 줄 `[memdb 일 N건 — task#…]` — 다른 세션 메시지의 `task#N` 신호로 깨운
                   입력이면 그 일의 본문(≤1500자)을 붙이고 가져감 처리, 보낸 일의 끝남 · 질문 한 줄 `[memdb 일 끝 …]`
                   — 모두 합쳐 한 번에. 같은 일은 한 번만(tasks.delivered_at · reported_at)
                   (13절 2단계, 0.8.1) 다른 기기(Remote Control) 메시지의 rc 머리 `[task#12 보낸곳 · 제목 · note#34]` 는
                   모델 호출 없이 이 DB 의 일(rc_in, 가져감)로 넣고 한 줄만, 한 줄 보고 `[task#12 끝|실패|질문 — …]` 는
                   보낸 일에 적기만(글 없음). 배달원이 넣은 입력 `[memdb 일 N건 — task#…]` 은 신호처럼 본문을 붙이고,
                   사람 입력으로 세지 않으며(원문 추출 · 선주입 제외) 허브의 끝남 줄에는 「대기(몰입 중)」도 함께
  (13절) 턴 이벤트마다 sessions.last_event(쉼/일함), SessionStart · UserPromptSubmit 때 조상 claude pid ·
                   SendMessage 주소(uds:/tmp/cc-socks/<pid>.sock) — memdb who · task put 의 깨우기 안내가 쓴다
  Stop · SessionEnd  PreCompact 와 같은 추출(출력 없음, 세션마다 advisory lock 으로 하나만).
                   SessionEnd 는 시간 예산 1.2초(env …SESSIONEND_HOOKS_TIMEOUT_MS 가 있으면 그 값 − 0.3초, 12절 4),
                   ended_at 을 적고 PreCompact 와 같이 뜻 후보를 뽑는다
  그 밖            기록만
  --bg hygiene SID · --bg catchup PATH SID  SessionStart 가 띄우는 백그라운드(잠금으로 하나만, 시간 상한 BG_LIMIT,
                   hook_events 에 event bg-hygiene · bg-catchup, session_id = 띄운 세션)
비밀값(12절 1): 원문 · 요약 · 오류 로그 · hook_events.note 에 넣기 전에 memdb_core.redact 로 가린다.
범위(11절 3): 범위 파일(설정 MEMDB_ROOTS_FILE, 기본 $MEMDB_HOME/conf/memdb_roots — 한 줄에 폴더 하나, # 주석,
  끝이 /** 면 그 아래 전부, 연 폴더 기준)에 덮이는 path 만 기록 · 주입 대상. 파일이 없거나 항목이 없으면 아무것도
  하지 않는다. 설정 MEMDB_INJECT=0 이면 기록만 하고 주입은 하지 않는다.

원칙: 어떤 오류도 Claude Code 를 막지 않는다 — 늘 exit 0, 오류는 $MEMDB_LOG_DIR/hook-errors.log 한 줄.
한 번 실행 2초 안(1.9초 감시 타이머가 넘으면 그대로 끝낸다).
시험: echo '{"hook_event_name":"Stop","session_id":"x","cwd":"'"$HOME"'/Workspace"}' | python3 memdb_hook.py
"""

import datetime as _dt
import json
import os
import re
import subprocess
import sys
import threading
import time

T0 = time.monotonic()
LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'lib')
if LIB not in sys.path:
    sys.path.insert(0, LIB)
import memdb_config as cfg  # noqa: E402

BASE = cfg.home()
LOG_DIR = cfg.get('MEMDB_LOG_DIR')
ERR_LOG = os.path.join(LOG_DIR, 'hook-errors.log')
ROOTS_FILE = cfg.get('MEMDB_ROOTS_FILE')
MEMDB_BIN = os.path.join(BASE, 'bin', 'memdb')
HARD_LIMIT = 1.9          # 이 초가 지나면 감시 타이머가 프로세스를 끝낸다
WORK_BUDGET = 1.5         # DB 접속 재시도는 여기까지만
READ_BUDGET = 1.2         # PreCompact: transcript 읽기는 여기까지(건너뛰는 줄 포함)
FLUSH_STOP = 1.4          # PreCompact: 이 뒤로는 새 묶음 쓰기를 시작하지 않는다
WRITE_STOP = 1.75         # PreCompact: 묶음 쓰기의 statement_timeout 끝(감시 타이머 전에 오류로 끝나게)
CHUNK_CHARS = 100_000     # PreCompact: 모은 글이 이만큼 되면 그 줄까지 넣고 commit
STATE_MAX = 4000
HUMAN_MAX = 2000
BASH_LINE_MAX = 200
BASH_ITEM_MAX = 400       # 한 항목에 넣는 Bash 명령 수 상한
BACKUP_AGE_H = 24
TAIL_SCAN = 4 * 1024 * 1024   # UserPromptSubmit: compact_boundary 를 찾는 transcript 끝 범위
INJECT_BUMP_S = 120           # PostCompact 가 SessionStart(compact) 주입 뒤 이 초 안에 오면 같은 요약으로 본다
PREINJECT_MS = 300            # 10절 3: 선주입 검색 statement_timeout
PREINJECT_LATEST = 1.3        # 이 초가 지났으면 선주입은 건너뛴다(2초 상한 안에서)
PREINJECT_PROMPT_MAX = 1000   # 입력 앞 이만큼만 낱말로 쓴다
INJECTED_KEEP = 200           # sessions.injected_ids 에 남기는 최근 id 수
SESSIONEND_BUDGET = 1.2       # 12절 4: SessionEnd 시간 예산(초). env …SESSIONEND_HOOKS_TIMEOUT_MS 가 있으면 그 값 − 0.3
SESSIONEND_MARGIN = 0.3
UNCONF_LATEST = 0.45          # 12절 2: 예산 끝까지 이 초보다 적게 남았으면 뜻 후보 뽑기는 건너뛴다
BG_ENABLED = os.environ.get('MEMDB_BG', 'on') != 'off'   # 시험용: off 면 백그라운드를 띄우지 않는다
BG_LIMIT = 300.0              # 백그라운드(--bg) 한 번의 시간 상한(초)
BG_STATEMENT_MS = 60000
HYGIENE_EVERY_S = 7 * 86400   # 12절 3: 주 1회
HYGIENE_RESPAWN_S = 3600      # 띄운 뒤 이 초 안에는 다시 띄우지 않는다(끝나면 last_hygiene_at 을 적는다)
CATCHUP_DAYS = 3              # 12절 4: 이 날수 안에 본 세션만 따라잡는다
CATCHUP_RESPAWN_S = 60
BG_LOCK_NS = 7302             # 백그라운드 advisory lock 의 첫 키

SUMMARY_INSTRUCTION = """요약을 쓸 때 맨 끝에 아래 네 블록을 이 제목 그대로 넣는다. 항목은 한 줄씩, 없으면 「- 없음」.
## 현재 상태
- (지금 무엇을 하던 중인지, 사용자 답을 기다리는 것)
## 결정
- 결정 내용 — 이유: … — 정한 사람: 사용자/제안
## 할 일
- 할 일 (일감 번호 있으면 #번호)
## 끝난 일
- 이번 구간에 끝낸 일
사용자의 원문 지시와 정정은 요약 본문에 그대로 인용한다."""

_ctx = {'event': '', 'session': '', 'cwd': ''}


def elapsed():
    return time.monotonic() - T0


def log_error(msg):
    """오류 한 줄을 hook-errors.log 에. 여기서도 실패하면 조용히 넘어간다."""
    try:
        line = '{} {} {} {} {}\n'.format(
            _dt.datetime.now().astimezone().isoformat(timespec='seconds'),
            _ctx['event'] or '-', _ctx['session'] or '-', _ctx['cwd'] or '-',
            re.sub(r'\s+', ' ', _redact(str(msg))).strip()[:500])
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(ERR_LOG, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass


def _redact(text):
    """memdb_core.redact 의 글(12절 1). core 를 못 불러오면 그대로(로그가 막히지 않게)."""
    try:
        return _core().redacted(text)
    except Exception:
        return text


def _watchdog():
    log_error(f'시간 초과 {HARD_LIMIT}s — 강제 종료')
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)


def read_input():
    try:
        raw = sys.stdin.buffer.read()
        d = json.loads(raw.decode('utf-8-sig', 'replace')) if raw.strip() else {}
        return d if isinstance(d, dict) else {}
    except Exception as e:
        log_error(f'stdin JSON 오류: {e}')
        return {}


def emit_context(event, text):
    if text:
        data = json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': text}})
        sys.stdout.buffer.write(data.encode('ascii'))
        sys.stdout.flush()


_roots_cache = []


def memdb_roots(mc):
    """conf/memdb_roots(11절 3) → memdb_core.read_roots 결과(없으면 None). 한 번 읽고 기억한다. 오류는 None."""
    if not _roots_cache:
        try:
            _roots_cache.append(mc.read_roots(ROOTS_FILE))
        except Exception as e:
            log_error(f'memdb_roots 읽기: {type(e).__name__}: {e}')
            _roots_cache.append(None)
    return _roots_cache[0]


def in_roots(path, mc):
    """path 가 memdb_roots 에 덮이는가. 연 폴더가 심볼릭 링크(…/team/x → /data/x)면 세션 path 는 링크를 푼
    ext.… 이므로, 연 폴더(CLAUDE_PROJECT_DIR)의 ltree 가 이 path 일 때는 폴더 글자로도 본다."""
    if mc is None:
        return False
    roots = memdb_roots(mc)
    if not roots:
        return False
    if mc.roots_match(path, roots):
        return True
    pd = os.environ.get('CLAUDE_PROJECT_DIR')
    return bool(pd and os.path.isdir(pd) and mc.dir_to_ltree(pd) == path and mc.roots_cover_dir(pd, roots))


def inject_enabled(path, mc=None):
    """이 path 가 주입 대상인가 — 설정 MEMDB_INJECT 가 켜져 있고 memdb_roots 에 덮이는가.

    CLAUDE_PROJECT_DIR(연 폴더)가 있으면 그 폴더의 ltree 도 path 와 같아야 한다 — 하위 폴더에서 연 세션
    (예: proj/client 에서 연 세션)이 예전에 조상 path(ws.proj)로 적혀 있어도 조상 상태를 주입받지 않게.
    """
    if not path or mc is None or not mc.inject_on() or not in_roots(path, mc):
        return False
    pd = os.environ.get('CLAUDE_PROJECT_DIR')
    if mc is not None and pd and os.path.isdir(pd):
        return mc.dir_to_ltree(pd) == path
    return True


def in_pilot(path, mc=None):
    """기록 범위: memdb_roots 에 덮이는 path(파일이 없으면 없음)."""
    return in_roots(path, mc)


def spawn_detached(argv):
    """기다리지 않는 백그라운드 실행(훅이 끝나도 계속 돈다)."""
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


# ---------------------------------------------------------------- DB 연결

def get_conn(mc, autostart):
    """못 붙으면 autostart 이고 기동 스크립트(설정 MEMDB_PG_START)가 있을 때 그것을 백그라운드로 띄우고
    WORK_BUDGET 까지 다시 시도."""
    try:
        return mc.connect(autostart=False, connect_timeout=2, statement_timeout_ms=1000)
    except mc.MemdbError as e:
        first = e
    if not autostart or not mc.PG_START:
        raise first
    try:
        spawn_detached(['bash', mc.PG_START])
    except OSError as e:
        raise mc.MemdbError(f'{first} · 기동 스크립트 실행 불가: {e}')
    while elapsed() < WORK_BUDGET:
        time.sleep(0.15)
        try:
            return mc.connect(autostart=False, connect_timeout=2, statement_timeout_ms=1000)
        except mc.MemdbError:
            continue
    raise mc.MemdbError(f'{first} (기동 스크립트를 백그라운드로 띄움)')


def session_row(conn, sid):
    if not sid:
        return None
    with conn.cursor() as c:
        c.execute('select path::text, transcript, last_extract_line from mem.sessions where session_id = %s',
                  (sid,))
        r = c.fetchone()
    conn.rollback()
    return r


TURN_EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop', 'SessionEnd')   # 13절: memdb who 의 쉼/일함 판단


def touch_session(conn, sid, path, cwd, transcript, ended=False, event=None, mc=None, source=None, receiver=True):
    """sessions upsert. path 는 처음 적은 값을 지킨다(중간 cd 로 바뀌지 않게). ended(SessionEnd)면 ended_at 을 적는다.
    13절(0.8.0): 턴 이벤트(SessionStart · UserPromptSubmit · Stop · SessionEnd)면 last_event · last_event_at 을,
    SessionStart · UserPromptSubmit 때는 조상 claude 프로세스 pid · 내장 SendMessage 주소를 적는다(memdb who).
    SessionStart(source=compact)는 턴 도중 자동 요약에도 오므로 last_event 를 바꾸지 않는다 — 앞 이벤트
    (일하는 중이면 UserPromptSubmit, 손으로 /compact 면 Stop)를 그대로 두어 몰입 중인 세션을 「쉼」으로 보이지 않게.
    receiver=False(주입 대상이 아닌 세션 — 훅이 일 한 줄 · 본문을 붙이지 않음)면 턴 이벤트 · pid · 주소를 적지 않는다
    (memdb who · task put 이 그 세션을 깨울 곳으로 내놓지 않게)."""
    if not sid:
        return
    ev = event if (receiver and event in TURN_EVENTS
                   and not (event == 'SessionStart' and source == 'compact')) else None
    pid = addr = None
    if mc is not None and receiver and event in ('SessionStart', 'UserPromptSubmit'):
        try:
            pid = mc.find_claude_pid()
            addr = mc.peer_addr_for(pid)
        except Exception as e:      # pid 를 못 찾아도 기록은 한다
            log_error(f'claude pid: {type(e).__name__}: {e}')
    with conn.cursor() as c:
        c.execute("""insert into mem.sessions(session_id, path, cwd, transcript, last_seen_at, ended_at,
                                              last_event, last_event_at, claude_pid, peer_addr)
                     values (%s, %s::ltree, %s, %s, now(), case when %s then now() end,
                             %s, case when %s::text is not null then now() end, %s, %s)
                     on conflict (session_id) do update set
                        path = coalesce(mem.sessions.path, excluded.path),
                        cwd = coalesce(excluded.cwd, mem.sessions.cwd),
                        transcript = coalesce(excluded.transcript, mem.sessions.transcript),
                        last_seen_at = now(),
                        ended_at = case when %s then now() else mem.sessions.ended_at end,
                        last_event = coalesce(excluded.last_event, mem.sessions.last_event),
                        last_event_at = coalesce(excluded.last_event_at, mem.sessions.last_event_at),
                        claude_pid = coalesce(excluded.claude_pid, mem.sessions.claude_pid),
                        peer_addr = case when excluded.claude_pid is not null then excluded.peer_addr
                                         else mem.sessions.peer_addr end""",
                  (sid, path, cwd or None, transcript or None, bool(ended), ev, ev, pid, addr, bool(ended)))
    conn.commit()


def record_event(conn, inp, ok, note):
    ev = inp.get('hook_event_name') or ''
    note = _redact(note or '')
    matcher = inp.get('source') or inp.get('trigger') or None
    with conn.cursor() as c:
        c.execute("""insert into mem.hook_events(event, matcher, session_id, cwd, ok, ms, note)
                     values (%s, %s, %s, %s, %s, %s, %s)""",
                  (ev, matcher, inp.get('session_id'), inp.get('cwd'), ok,
                   int(elapsed() * 1000), (note or '')[:1000] or None))
        if not ok:
            c.execute("""insert into mem.meta(key, value, updated_at) values ('last_error', %s, now())
                         on conflict (key) do update set value = excluded.value, updated_at = now()""",
                      (f'hook {ev}: {note}'[:1000],))
    conn.commit()


# ---------------------------------------------------------------- SessionStart

def maybe_backup(mc, conn):
    """마지막 백업이 24시간 넘었으면(또는 없으면) memdb backup 을 백그라운드로. 30분 안에 띄운 적 있으면 생략."""
    now = _dt.datetime.now().astimezone()
    b = mc.meta_get(conn, 'last_backup')
    if b and b[0]:
        try:
            if (now - _dt.datetime.fromisoformat(b[0])).total_seconds() < BACKUP_AGE_H * 3600:
                return ''
        except ValueError:
            pass
    s = mc.meta_get(conn, 'backup_spawned_at')
    if s and s[1] and (now - s[1]).total_seconds() < 1800:
        return ''
    mc.meta_set(conn, 'backup_spawned_at', now.isoformat(timespec='seconds'))
    spawn_detached([sys.executable or 'python3', MEMDB_BIN, 'backup'])
    return '백업 띄움'


def mark_injected(conn, sid):
    if not sid:
        return
    with conn.cursor() as c:
        c.execute('update mem.sessions set last_inject_at = now() where session_id = %s', (sid,))
    conn.commit()


def clear_injected(conn, sid):
    """요약(compact) 뒤: 선주입 기록을 비운다(10절 3 — 요약 뒤에는 같은 항목을 다시 넣을 수 있게)."""
    if not sid:
        return
    with conn.cursor() as c:
        c.execute("update mem.sessions set injected_ids = '{}' where session_id = %s and injected_ids <> '{}'", (sid,))
    conn.commit()


def mark_state_tasks(mc, conn, text, sid):
    """13절: 상태 글에 보인 받은 일은 delivered(다음 입력에 같은 일을 또 붙이지 않게), 보낸 일의 끝남 · 질문은 reported.
    오류는 기록만(주입은 이미 나갔다). 반환 설명 꼬리."""
    try:
        recv, sent = mc.state_task_ids(text)
        if recv or sent:
            mc.mark_tasks_seen(conn, recv, sent, sid)
            return f' · 일 받은 {len(recv)} · 보낸 {len(sent)}'
    except Exception as e:
        log_error(f'state 일 표시: {type(e).__name__}: {e}')
        try:
            conn.rollback()
        except Exception:
            pass
    return ''


def on_session_start(mc, conn, inp, path, sid):
    notes = []
    if inp.get('source') in ('compact', 'clear'):
        clear_injected(conn, sid)
    on = inject_enabled(path, mc)
    # 12-16 실측: SessionStart(compact) 는 PostCompact 보다 먼저 와서 갱신 전 상태를 넣는다 → 요약 뒤 주입은
    # UserPromptSubmit(post_compact_state)이 PostCompact 뒤에 한 번만 한다
    if on and inp.get('source') in ('startup', 'clear', 'resume'):
        text = mc.state_text(conn, path, STATE_MAX)
        emit_context('SessionStart', text)     # 먼저 낸다 — 표시만 하고 못 낸 채 끝나는 일이 없게
        if text:
            mark_injected(conn, sid)
            notes.append(f'주입 {len(text)}자' + mark_state_tasks(mc, conn, text, sid))
        else:
            notes.append('주입 0자')
    else:
        notes.append('주입 대상 아님' if not on else f'주입 안 함(source={inp.get("source")})')
    b = maybe_backup(mc, conn)
    if b:
        notes.append(b)
    for fn in (maybe_hygiene, maybe_catchup):   # 12절 3·4: 분리된 백그라운드 — 기다리지 않는다
        try:
            x = fn(mc, conn, path, sid)
        except Exception as e:
            x = f'{fn.__name__} 오류 {type(e).__name__}'
            log_error(f'{fn.__name__}: {type(e).__name__}: {e}')
            try:
                conn.rollback()
            except Exception:
                pass
        if x:
            notes.append(x)
    return ' · '.join(notes)


def _bg_argv(*args):
    return [sys.executable or 'python3', os.path.realpath(__file__), '--bg', *args]


def _meta_age_s(mc, conn, key):
    """meta key 의 updated_at 으로부터 지난 초(없으면 None)."""
    r = mc.meta_get(conn, key)
    conn.rollback()
    if not r or not r[1]:
        return None
    return (_dt.datetime.now().astimezone() - r[1]).total_seconds()


def maybe_hygiene(mc, conn, path, sid):
    """12절 3: mem.meta.last_hygiene_at 이 7일 넘었으면(없으면) 분리된 백그라운드로 위생 보고(--bg hygiene).
    1시간 안에 띄운 적 있으면 생략. 시각은 백그라운드가 끝나며 적는다."""
    if not BG_ENABLED:
        return ''
    age = _meta_age_s(mc, conn, 'last_hygiene_at')
    if age is not None and age < HYGIENE_EVERY_S:
        return ''
    sp = _meta_age_s(mc, conn, 'hygiene_spawned_at')
    if sp is not None and sp < HYGIENE_RESPAWN_S:
        return ''
    mc.meta_set(conn, 'hygiene_spawned_at', _dt.datetime.now().astimezone().isoformat(timespec='seconds'))
    spawn_detached(_bg_argv('hygiene', sid or '-'))
    return '위생 띄움'


def maybe_catchup(mc, conn, path, sid):
    """12절 4: 같은 path 의 다른 세션 가운데 최근 3일 안에 본 · 추출이 시간 예산으로 끊긴(extract_cut) 것이 있으면
    분리된 백그라운드로 마저 뽑는다(--bg catchup). 같은 path 로 1분 안에 띄운 적 있으면 생략."""
    if not BG_ENABLED:
        return ''
    with conn.cursor() as c:
        c.execute("""select count(*) from mem.sessions
                     where path = %s::ltree and session_id <> %s and extract_cut
                       and last_seen_at > now() - make_interval(days => %s)""", (path, sid or '', CATCHUP_DAYS))
        n = c.fetchone()[0]
    conn.rollback()
    if not n:
        return ''
    key = f'catchup_spawned_at:{path}'
    sp = _meta_age_s(mc, conn, key)
    if sp is not None and sp < CATCHUP_RESPAWN_S:
        return ''
    mc.meta_set(conn, key, _dt.datetime.now().astimezone().isoformat(timespec='seconds'))
    spawn_detached(_bg_argv('catchup', path, sid or '-'))
    return f'따라잡기 띄움({n}세션)'


# ---------------------------------------------------------------- PreCompact (추출)

_STRIP_TAGS = ('system-reminder', 'ide_opened_file', 'ide_selection', 'task-notification',
               'local-command-stdout', 'local-command-stderr', 'local-command-caveat')
_STRIP_RE = re.compile(r'<(' + '|'.join(_STRIP_TAGS) + r')\b[^>]*>.*?</\1>', re.S)
_SKIP_PREFIX = ('<task-notification', '<local-command', '[Request interrupted')
# 7절 4: 이 글로 시작하는 줄은 뺀다(슬래시 명령 껍데기 · 로컬 명령 출력)
_NOISE_LINE_PREFIX = ('<command-name>', '<command-message>', '<local-command-stdout>')
# 7절 4: 다른 훅이 넣은 입력(예: 자동 저장 알림)은 통째로 뺀다 — 설정 MEMDB_NOISE_PREFIXES(| 로 나눔)로 더한다.
# 13절 0.8.1: 배달원(memdb dispatch)이 넣은 입력 `[memdb 일 …` 도 사람 입력이 아니다(늘 뺀다)
# 0.8.2: isMeta 로 오는 입력 중 사람 입력으로 칠 것 — 설정 MEMDB_META_HUMAN(쉼표로 나눔, 지금은 telegram 만). 기본 꺼짐.
# 텔레그램 채널 플러그인 입력은 isMeta 로 오되 본문이 `<channel source="plugin:telegram…">…</channel>` 로 감싸여 있다.
_META_HUMAN = {x.strip().lower() for x in (cfg.get('MEMDB_META_HUMAN', '') or '').split(',') if x.strip()}
_TG_KEY_RE = re.compile(r'<channel\b[^>]*?\bmessage_id="([^"]+)"')


def _tg_head(d):
    m = d.get('message')
    c = m.get('content') if isinstance(m, dict) else None
    a = d.get('attachment')
    s = c if isinstance(c, str) else (a.get('prompt') if isinstance(a, dict) else '')
    return str(s or '')[:600]


_TG_CHANNEL_RE = re.compile(r'\A\s*<channel\s+source="plugin:telegram[^">]*"[^>]*>(.*?)(?:</channel>)?\s*\Z', re.S)
_NOISE_INPUT_PREFIX = tuple(x for x in (cfg.get('MEMDB_NOISE_PREFIXES', '') or '').split('|') if x) + ('[memdb 일 ',)


def _line_date(d):
    ts = d.get('timestamp')
    if isinstance(ts, str) and ts:
        try:
            return _dt.datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone().date()
        except ValueError:
            pass
    return _dt.date.today()


def _human_text(d):
    """사람 입력이면 본문, 아니면 None. tool_result · isMeta · 요약문 · 알림은 뺀다(0.8.2: MEMDB_META_HUMAN=telegram 이면 텔레그램 채널 입력은 isMeta 여도 넣는다)."""
    if d.get('type') == 'attachment':
        # 0.8.2: 모델이 일하는 도중 들어온 텔레그램 입력 — attachment.type queued_command, attachment.prompt 문자열
        a = d.get('attachment')
        if not ('telegram' in _META_HUMAN and isinstance(a, dict) and a.get('type') == 'queued_command'
                and not d.get('isSidechain') and isinstance(a.get('prompt'), str)):
            return None
        d = {'type': 'user', 'isMeta': True, 'message': {'content': a['prompt']}}
    if d.get('type') != 'user' or d.get('isCompactSummary') or d.get('isSidechain'):
        return None
    m = d.get('message')
    cont = m.get('content') if isinstance(m, dict) else None
    if d.get('isMeta'):
        # 0.8.2: 설정이 켜졌고 텔레그램 채널 입력(문자열 본문)일 때만 사람 입력으로 — 감싼 태그를 벗기고 본문만. 그 밖의 isMeta 는 지금처럼 뺀다
        mt = _TG_CHANNEL_RE.match(cont) if ('telegram' in _META_HUMAN and isinstance(cont, str)) else None
        if not mt:
            return None
        cont = mt.group(1).strip()
        if not cont:
            return None
    if isinstance(cont, str):
        parts = [cont]
    elif isinstance(cont, list):
        if any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in cont):
            return None
        parts = [b.get('text') or '' for b in cont if isinstance(b, dict) and b.get('type') == 'text']
    else:
        return None
    out = []
    for p in parts:
        if p.lstrip().startswith(_SKIP_PREFIX + _NOISE_INPUT_PREFIX):
            continue
        p = _STRIP_RE.sub('', p)
        p = '\n'.join(ln for ln in p.split('\n') if not ln.lstrip().startswith(_NOISE_LINE_PREFIX)).strip()
        if p and not p.startswith(_NOISE_INPUT_PREFIX):
            out.append(p)
    return '\n'.join(out) or None


# 12절 2: transcript 의 Bash 에서 memdb wrap 을 부른 줄(같은 턴 안 wrap — 그 앞 사람 입력은 wrap 앞으로 센다)
_WRAP_CMD_RE = re.compile(r'\bmemdb["\']?\s+wrap\b')
WRAP_MARK_SLACK_S = 30        # wrap 줄 시각과 sessions.last_wrap_at 비교의 여유(같은 기계 시계 차)
WRAP_SCAN_CHARS = 2000        # Bash 명령에서 memdb wrap 을 찾는 앞부분(heredoc 본문 끝까지 보지 않게)


def _line_ts(d):
    """줄의 timestamp(aware datetime) 또는 None."""
    ts = d.get('timestamp')
    if isinstance(ts, str) and ts:
        try:
            return _dt.datetime.fromisoformat(ts.replace('Z', '+00:00'))
        except ValueError:
            pass
    return None


def _flush_extract(mc, conn, tp, path, sid, lo, hi, humans, files, bashes, wrap_mark=None, sent=None):
    """lo–hi 줄에서 모은 것을 넣고 last_extract_line = hi 로 commit. 반환 새 항목 수.

    쓰기가 감시 타이머(HARD_LIMIT)에 걸려 commit 없이 끝나지 않도록, 남은 시간을 statement_timeout 으로
    걸어 늦으면 오류(롤백 · 기록)로 끝나게 한다. 앞 묶음에서 commit 한 것은 남는다.

    wrap_mark(12절 2): 이 묶음 안 마지막 `memdb wrap` Bash 줄의 (시각, 그 뒤 사람 입력 수). wrap 이 실제로 이 세션을
    0 으로 만들었으면(last_wrap_at ≥ 그 줄 시각 − 여유) human_since_wrap 을 「그 뒤 입력 수」로 둔다 — 같은 턴 안
    wrap 앞의 입력을 wrap 뒤로 세지 않게. 아니면(다른 path 로 wrap · 도움말 · grep 등) 지금처럼 더한다.

    sent(13절 0.8.1, 12-17 검토 결함): 이 묶음의 rc 머리 SendMessage [(task id, 보낸곳, 주소)] — 같은 commit 에서
    그 일의 reply_to 에 적는다(mc.rc_mark_sent). savepoint 안에서 하므로 실패해도 추출은 그대로 넣는다(기록만).
    """
    rows = []
    for ln, on, uuid, t in humans:
        t = mc.redacted(t)                       # 12절 1: 비밀값 가림 · <private> 생략
        title = '사람 입력: ' + mc.clip(mc.one_line(t), 150)
        h = mc.item_hash('memdb-hook', 'human', path, uuid or f'{tp}:{ln}')
        rows.append((path, 'raw', 'active', title, mc.clip(t, HUMAN_MAX), mc.norm_issue(_issue(t)),
                     on, sid, f'{tp}:{ln}', h))
    for on, lst in sorted(files.items()):
        body = mc.redacted('\n'.join(lst))
        h = mc.item_hash('memdb-hook', 'files', path, sid, on, f'{lo}-{hi}', body)  # 턴마다 같은 목록이어도 각각 남긴다
        rows.append((path, 'raw', 'active', f'바뀐 파일 {len(lst)}개 ({on:%m-%d})', body, None,
                     on, sid, f'{tp}:{lo}-{hi}', h))
    for on, lst in sorted(bashes.items()):
        more = len(lst) - BASH_ITEM_MAX
        body = mc.redacted('\n'.join(lst[:BASH_ITEM_MAX]) + (f'\n… (그 밖 {more}개)' if more > 0 else ''))
        h = mc.item_hash('memdb-hook', 'bash', path, sid, on, f'{lo}-{hi}', body)
        rows.append((path, 'raw', 'active', f'Bash 명령 {len(lst)}개 ({on:%m-%d})', body, None,
                     on, sid, f'{tp}:{lo}-{hi}', h))
    left_ms = int((WRITE_STOP - elapsed()) * 1000)
    if left_ms < 50:
        raise TimeoutError(f'쓰기 시간 부족(줄 {lo}–{hi} 못 넣음)')
    new = 0
    with conn.cursor() as c:
        c.execute("select set_config('statement_timeout', %s, true)", (str(left_ms),))
        if rows:
            import psycopg2.extras
            ins = psycopg2.extras.execute_values(
                c, """insert into mem.items(path, kind, status, title, body, issue, happened_on,
                                            session_id, source, hash)
                      values %s on conflict (hash) do nothing returning id""",
                rows, template='(%s::ltree, %s, %s, %s, %s, %s, %s, %s, %s, %s)', page_size=500, fetch=True)
            new = len(ins)
        if sent:
            c.execute('savepoint memdb_rc_sent')
            try:
                mc.rc_mark_sent(c, sent)
                c.execute('release savepoint memdb_rc_sent')
            except Exception as e:
                c.execute('rollback to savepoint memdb_rc_sent')
                log_error(f'rc 보낸 주소 못 적음(추출은 계속): {type(e).__name__}: {e}')
        # 12절 2: 사람 입력 수를 더한다(wrap · 요약 블록이 0 으로) — 같은 commit 이라 다시 읽어도 두 번 세지 않는다.
        # 묶음 안에 wrap 줄이 있고 그 wrap 이 이 세션을 0 으로 만들었으면 「wrap 줄 뒤 입력 수」로 둔다
        if wrap_mark is None:
            c.execute("""update mem.sessions set last_extract_line = %s, transcript = %s,
                                                 human_since_wrap = human_since_wrap + %s
                         where session_id = %s""", (hi, tp, len(humans), sid))
        else:
            mts, after = wrap_mark
            c.execute("""update mem.sessions set last_extract_line = %s, transcript = %s,
                                 human_since_wrap = case
                                     when last_wrap_at is not null
                                      and (%s::timestamptz is null
                                           or last_wrap_at >= %s::timestamptz - make_interval(secs => %s))
                                     then %s else human_since_wrap + %s end
                         where session_id = %s""",
                      (hi, tp, mts, mts, WRAP_MARK_SLACK_S, after, len(humans), sid))
        c.execute("""insert into mem.meta(key, value, updated_at) values ('last_extract', %s, now())
                     on conflict (key) do update set value = excluded.value, updated_at = now()""",
                  (_dt.datetime.now().astimezone().isoformat(timespec='seconds'),))
    conn.commit()
    return new


def extract_transcript(mc, conn, inp, path, sid, keep_cut=False):
    """transcript 를 sessions.last_extract_line 다음 줄부터 읽어 raw 항목으로. 반환 설명 글.

    모은 글이 CHUNK_CHARS 를 넘을 때마다 그 줄까지 넣고 commit 한다(묶음마다 last_extract_line 전진).
    읽기는 READ_BUDGET 까지, 마지막 쓰기는 WRITE_STOP 까지. 한 번에 다 못 하면 다음 PreCompact 가 이어 한다.
    keep_cut(SessionEnd · 끝난 세션 따라잡기): 끝까지 뽑아도 extract_cut 을 true 로 둔다 — 뒤의 뜻 후보 뽑기가
    끝나야 unconfirmed_after 가 false 로 만든다(중간에 죽거나 건너뛰면 따라잡기가 다시 한다).
    _ctx['extract_cut'] 에 끊김 여부(끝까지 = False)를 남긴다.
    """
    tp = inp.get('transcript_path')
    if not tp or not os.path.isfile(tp):
        _ctx['extract_cut'] = False
        if not keep_cut:
            set_extract_cut(conn, sid, False)    # 따라잡기가 없는 파일을 거듭 찾지 않게
        return 'transcript 없음'
    _ctx['extract_cut'] = True
    set_extract_cut(conn, sid, True)         # 12절 4: 끝까지 읽으면 false — 감시 타이머로 죽으면 true 로 남는다
    row = session_row(conn, sid)
    start = 0
    if row and row[1] == tp:
        start = row[2] or 0
    tot = {'human': 0, 'files': 0, 'bash': 0, 'new': 0, 'commits': 0}
    humans, files, bashes = [], {}, {}   # files/bashes: date → [..]
    chunk_lo, size = start + 1, 0
    last_done, lineno, cut = start, 0, False
    mark = None                          # 12절 2: 이 묶음의 마지막 memdb wrap 줄 [시각, 그 뒤 사람 입력 수]
    sent = []                            # 13절 0.8.1: 이 묶음의 rc 머리 SendMessage [(task id, 보낸곳, 주소)]
    tg_seen = set()                      # 0.8.2: 이번 읽기에서 넣은 텔레그램 입력의 message_id(① 와 ② 겹침 방지)

    def flush():
        nonlocal humans, files, bashes, chunk_lo, size, mark, sent
        if last_done < chunk_lo:
            return
        tot['new'] += _flush_extract(mc, conn, tp, path, sid, chunk_lo, last_done, humans, files, bashes,
                                     wrap_mark=tuple(mark) if mark else None, sent=sent)
        mark, sent = None, []
        tot['human'] += len(humans)
        tot['files'] += len(files)
        tot['bash'] += len(bashes)
        tot['commits'] += 1
        humans, files, bashes = [], {}, {}
        chunk_lo, size = last_done + 1, 0

    with open(tp, 'rb') as f:
        for lineno, raw in enumerate(f, 1):
            if elapsed() > READ_BUDGET:
                cut = True
                break
            if lineno <= start:
                continue
            if not raw.endswith(b'\n'):
                break                       # 아직 쓰는 중인 마지막 줄은 다음 번에
            if size >= CHUNK_CHARS:
                flush()
            last_done = lineno
            is_user = b'"type":"user"' in raw
            if not is_user and _META_HUMAN and b'"queued_command"' in raw and b'"type":"attachment"' in raw:
                is_user = True              # 0.8.2: 도중 입력(attachment) — _human_text 가 걸러낸다
            if not is_user and b'"tool_use"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            on = _line_date(d)
            if is_user:
                t = _human_text(d)
                if t and d.get('isMeta') or t and d.get('type') == 'attachment':
                    # 같은 텔레그램 입력이 ① 턴 시작 입력과 ② 도중 입력 둘로 오면 겹치지 않게 — 채널 태그의 message_id 로 이번 읽기 안에서 거른다
                    mm = _TG_KEY_RE.search(_tg_head(d))
                    if mm:
                        if mm.group(1) in tg_seen:
                            t = None
                        else:
                            tg_seen.add(mm.group(1))
                if t:
                    humans.append((lineno, on, d.get('uuid'), t))
                    size += min(len(t), HUMAN_MAX)
                    if mark:
                        mark[1] += 1
                continue
            if d.get('type') != 'assistant' or d.get('isSidechain'):
                continue
            cont = (d.get('message') or {}).get('content')
            if not isinstance(cont, list):
                continue
            for b in cont:
                if not isinstance(b, dict) or b.get('type') != 'tool_use':
                    continue
                name, ti = b.get('name'), b.get('input') or {}
                if name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit') and isinstance(ti, dict):
                    fp = ti.get('file_path') or ti.get('notebook_path')
                    if fp:
                        lst = files.setdefault(on, [])
                        if fp not in lst:
                            lst.append(fp)
                            size += len(fp)
                elif name == 'Bash' and isinstance(ti, dict) and ti.get('command'):
                    first = mc.clip(ti['command'].strip().split('\n', 1)[0], BASH_LINE_MAX)
                    bashes.setdefault(on, []).append(first)
                    size += len(first)
                    if _WRAP_CMD_RE.search(ti['command'][:WRAP_SCAN_CHARS]):
                        mark = [_line_ts(d), 0]
                elif name == 'SendMessage':
                    rs = mc.rc_sent_in_block(b)
                    if rs:
                        sent.append(rs)

    if elapsed() < FLUSH_STOP:
        flush()
    elif last_done >= chunk_lo:
        cut = True                          # 넣지 못한 마지막 묶음은 다음 번에 다시 읽는다
    done_to = chunk_lo - 1
    _ctx['extract_cut'] = cut
    if not cut and not keep_cut:            # 끊겼으면 시작 때 적은 true 그대로 — 예산 끝에 쓰기를 더 하지 않는다
        set_extract_cut(conn, sid, False)
    if done_to == start:
        msg = f'새 줄 없음(줄 {start}까지 읽음)' if not cut else f'진전 없음(줄 {start}에서 시간 예산으로 중단, 다음에 다시)'
        return msg
    return (f'추출 줄 {start + 1}–{done_to} · 사람 {tot["human"]} · 파일묶음 {tot["files"]} · '
            f'Bash묶음 {tot["bash"]} · 새 항목 {tot["new"]} · commit {tot["commits"]}'
            + (' · 시간 예산으로 중단(다음에 이어서)' if cut else ''))


EXTRACT_LOCK_NS = 7301    # advisory lock 의 첫 키(다른 잠금과 섞이지 않게)


def set_extract_cut(conn, sid, cut):
    """sessions.extract_cut(12절 4) — 시간 예산으로 다 못 뽑았나."""
    if not sid:
        return
    with conn.cursor() as c:
        c.execute('update mem.sessions set extract_cut = %s where session_id = %s and extract_cut <> %s',
                  (bool(cut), sid, bool(cut)))
    conn.commit()


def unconfirmed_after(mc, conn, sid, final=False):
    """12절 2: 추출 뒤 뜻 후보 뽑기(PreCompact · SessionEnd · 끝난 세션 따라잡기). 예산 끝까지 UNCONF_LATEST 초보다
    적게 남았으면 건너뛴다. 오류는 기록만.

    final(SessionEnd · 끝난 세션 따라잡기 — 다음 요약이 오지 않는다): 추출은 extract_cut 을 true 로 둔 채 끝나므로
    (keep_cut), 뜻 후보를 끝까지 뽑았고 추출도 끝까지 했을 때만 false 로 만든다. 건너뜀 · 시간으로 일부만 · 오류면
    true 로 두어(없으면 적어) 같은 path 의 다음 SessionStart 따라잡기가 다시 뽑게 한다(최근 3일 안)."""
    left = HARD_LIMIT - 0.1 - elapsed()
    done, note = False, ''
    if left < UNCONF_LATEST:
        note = '뜻 후보 건너뜀(시간' + (' — 따라잡기가 다시)' if final else ')')
    else:
        try:
            with conn.cursor() as c:  # 문장마다 (남은 시간 − 0.15초)/3, 줄 훑기는 남은 시간 − 0.25초(기록 · 끝내기 몫)
                c.execute("select set_config('statement_timeout', %s, true)", (str(int((left - 0.15) * 1000 / 3)),))
            _n, note, done = mc.make_unconfirmed(conn, sid, time_budget=max(left - 0.25, 0.05))
        except Exception as e:
            log_error(f'뜻 후보: {type(e).__name__}: {e}')
            try:
                conn.rollback()
            except Exception:
                pass
            note = f'뜻 후보 오류 {type(e).__name__}'
    if final:
        try:
            if not done:
                set_extract_cut(conn, sid, True)
            elif _ctx.get('extract_cut') is False:
                set_extract_cut(conn, sid, False)
        except Exception as e:
            log_error(f'뜻 후보 표시: {type(e).__name__}: {e}')
            try:
                conn.rollback()
            except Exception:
                pass
    return note


def extract_locked(mc, conn, inp, path, sid, keep_cut=False):
    """세션 하나의 추출은 하나만 돈다. 잠금을 못 잡으면 건너뛴다(앞 실행이 같은 줄을 넣는다).

    추출은 묶음마다 commit 하므로 트랜잭션 잠금(xact)이 아니라 세션 잠금을 쓰고 끝에 푼다.
    감시 타이머로 프로세스가 끝나도 연결이 끊기면 서버가 잠금을 푼다.
    """
    key = sid or inp.get('transcript_path') or ''
    _ctx['extract_cut'] = None               # 잠금을 못 잡으면 모름(None) — unconfirmed_after 가 false 로 만들지 않는다
    with conn.cursor() as c:
        c.execute('select pg_try_advisory_lock(%s, hashtext(%s))', (EXTRACT_LOCK_NS, key))
        got = c.fetchone()[0]
    conn.commit()
    if not got:
        return '추출 건너뜀(같은 세션 추출이 도는 중)'
    try:
        return extract_transcript(mc, conn, inp, path, sid, keep_cut=keep_cut)
    finally:
        try:
            conn.rollback()
            with conn.cursor() as c:
                c.execute('select pg_advisory_unlock(%s, hashtext(%s))', (EXTRACT_LOCK_NS, key))
            conn.commit()
        except Exception:
            pass


_ISSUE_RE = re.compile(r'(?<![\w&#])#(\d{5})(?!\d)')


def _issue(text):
    m = _ISSUE_RE.search(text or '')
    return '#' + m.group(1) if m else None


def topic_hint_line(mc, conn, path):
    """요약 지시 뒤에 「항목 앞에 [트랙] — 이 경로의 트랙: …」 한 줄(8절 5). 반환 낸 글자 수(못 내면 0).

    지시 글은 DB 와 무관하게 먼저 나갔으므로 이 줄은 그 뒤에 붙는다. 오류는 기록만 하고 추출을 막지 않는다.
    """
    try:
        line = mc.topic_hint(conn, path)
        conn.rollback()
    except Exception as e:
        log_error(f'트랙 줄: {type(e).__name__}: {e}')
        try:
            conn.rollback()
        except Exception:
            pass
        return 0
    if line:
        sys.stdout.write(line + '\n')
        sys.stdout.flush()
    return len(line)


# ---------------------------------------------------------------- PostCompact

def _core():
    import memdb_core
    return memdb_core


def parse_blocks(summary):
    """요약 끝의 네 블록 — memdb_core.parse_blocks 로 옮김(7절 5). 시험 · 예전 호출용으로 남긴다."""
    return _core().parse_blocks(summary)


def session_default_topics(mc, conn, path, sid):
    """sessions.current_topic(최신 memdb wrap --topic) → 정식 이름 목록. 없거나 사전에서 못 풀면 []."""
    if not sid:
        return []
    with conn.cursor() as c:
        c.execute('select current_topic from mem.sessions where session_id = %s', (sid,))
        r = c.fetchone()
    if not r or not r[0]:
        return []
    try:
        return mc.resolve_topics(conn, path, r[0])
    except mc.MemdbError:
        return []


def on_post_compact(mc, conn, inp, path, sid):
    summary = inp.get('compact_summary') or ''
    now = _dt.datetime.now()
    deft = session_default_topics(mc, conn, path, sid)
    r = mc.apply_blocks(conn, path, summary, session_id=sid, source=f'PostCompact:{sid}',
                        title=f'요약 {now:%m-%d %H:%M} ({inp.get("trigger") or "?"})',
                        summary_hash=mc.item_hash('memdb-hook', 'summary', path, sid, summary), commit=False,
                        default_topics=deft, alt=False)   # 12절 3: 훅은 대체 후보를 내지 않는다(상태 주입 줄에 개수)
    if sid:
        with conn.cursor() as c:
            c.execute("""update mem.sessions set last_compact_at = now(), injected_ids = '{}'
                         where session_id = %s""", (sid,))
    conn.commit()
    notes = []
    if summary.strip():
        notes.append(f'summary {len(summary)}자')
    notes.append('블록 ' + ('·'.join(r['blocks']) or '없음'))
    missing = r['missing']
    if missing:
        # 요약 지시는 네 블록을 늘 넣게 한다(없으면 「- 없음」). 빠졌으면 제목을 못 알아본 것 — 조용히 넘기지 않는다
        notes.append('블록 빠짐: ' + '·'.join(missing) + ('(이전 context 유지)' if '현재 상태' in missing else ''))
    cnt = {'context': r['context'], 'decision': r['decision'], 'todo': r['todo'],
           'todo_skip': r['skip_todo'], 'done_close': len(r['done_close_ids']), 'done_new': r['done_new'],
           'done_skip': r['skip_done'], 'no_topic': r['no_topic']}
    notes.append(' '.join(f'{k}={v}' for k, v in cnt.items() if v))
    if deft:
        notes.append('기본 토픽 ' + ','.join(deft))
    if r['unknown_topics']:
        notes.append('모르는 토픽 ' + ', '.join(f'{n}(→{"/".join(s) or "-"})' for n, s in r['unknown_topics']))
    return ' · '.join(x for x in notes if x), not missing


# ---------------------------------------------------------------- UserPromptSubmit (요약 뒤 주입 보완, 7절 9)

def last_boundary_at(tp):
    """transcript 끝 TAIL_SCAN 바이트 안의 마지막 compact_boundary 시각(aware datetime) 또는 None."""
    if not tp or not os.path.isfile(tp):
        return None
    with open(tp, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        off = max(0, size - TAIL_SCAN)
        f.seek(off)
        buf = f.read()
    if off:
        nl = buf.find(b'\n')
        buf = buf[nl + 1:] if nl >= 0 else b''
    for ln in reversed(buf.split(b'\n')):
        if b'"compact_boundary"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get('subtype') != 'compact_boundary':
            continue
        ts = d.get('timestamp')
        if isinstance(ts, str) and ts:
            try:
                t = _dt.datetime.fromisoformat(ts.replace('Z', '+00:00'))
                return t if t.tzinfo else t.astimezone()
            except ValueError:
                pass
    return None


def post_compact_state(mc, conn, inp, path, sid):
    """마지막 주입 뒤에 요약이 있었으면 (state 글(없으면 ''), 설명, 표시할지).

    last_inject_at 은 여기서 적지 않는다 — 부른 쪽이 글을 내보낸 뒤에 적는다(내보내기 전에 오류 · 시간 초과로
    끝나면 다음 입력에서 다시 넣도록).
    """
    if not sid:
        return '', '', False
    with conn.cursor() as c:
        c.execute('select last_compact_at, last_inject_at, transcript from mem.sessions where session_id = %s',
                  (sid,))
        row = c.fetchone()
    conn.rollback()
    if not row:
        return '', '', False
    last_compact, last_inject, tp = row
    times = [t for t in (last_compact, last_boundary_at(inp.get('transcript_path') or tp)) if t]
    if not times:
        return '', '', False
    compact_at = max(times)
    if last_inject is not None and compact_at <= last_inject:
        return '', '', False
    text = mc.state_text(conn, path, STATE_MAX)
    # 글이 비어도 이 요약은 처리한 것으로 본다(입력마다 다시 보지 않게) — 표시는 내보낸 뒤
    return text, f'요약 뒤 주입 {len(text)}자 (요약 {compact_at.astimezone():%m-%d %H:%M})', True


# ---------------------------------------------------------------- UserPromptSubmit (관련 항목 선주입, 10절 3)

# 훅 · 다른 세션이 넣은 입력은 선주입하지 않는다
_PREINJECT_SKIP = _NOISE_INPUT_PREFIX + ('<cross-session-message', '<task-notification', '<local-command',
                                         '<command-name>', '<command-message>')


def preinject(mc, conn, inp, path, sid):
    """입력에 트리거(일감 번호 · 과거를 묻는 말 · 토픽 이름)가 있으면 search(path 와 자손) 상위 4건(이미 넣은 id
    빼고) ≤600자. 반환 (글, 설명, 넣은 id). 검색은 statement_timeout PREINJECT_MS — 넘으면 넣지 않는다.
    injected_ids 는 여기서 적지 않는다(부른 쪽이 내보낸 뒤에 적는다)."""
    prompt = inp.get('prompt') or ''
    if not sid or not prompt.strip():
        return '', '', []
    if prompt.lstrip().startswith(_PREINJECT_SKIP) or '<cross-session-message' in prompt:
        return '', '', []
    if elapsed() > PREINJECT_LATEST:
        return '', '선주입 건너뜀(시간)', []
    prompt = prompt[:PREINJECT_PROMPT_MAX]
    t0 = time.monotonic()
    try:
        with conn.cursor() as c:
            c.execute("select set_config('statement_timeout', %s, true)", (str(PREINJECT_MS),))
        trig = mc.related_trigger(conn, path, prompt)
        if not trig:
            conn.rollback()
            return '', '', []
        with conn.cursor() as c:
            c.execute('select injected_ids from mem.sessions where session_id = %s', (sid,))
            r = c.fetchone()
        text, ids = mc.related_text(conn, path, prompt, exclude=(r[0] if r else None) or ())
        conn.rollback()
    except mc.psycopg2.errors.QueryCanceled:
        conn.rollback()
        return '', f'선주입 시간 초과({PREINJECT_MS}ms)', []
    ms = int((time.monotonic() - t0) * 1000)
    if not text:
        return '', f'선주입 0건({trig}, {ms}ms)', []
    return text, f'선주입 {len(ids)}건 {len(text)}자({trig}, {ms}ms)', ids


def save_injected(conn, sid, ids):
    """선주입한 id 를 sessions.injected_ids 끝에 더한다(최근 INJECTED_KEEP 개만)."""
    with conn.cursor() as c:
        c.execute("""update mem.sessions
                        set injected_ids = (select coalesce(array_agg(x order by n), '{}')
                                              from (select x, n from unnest(injected_ids || %s::bigint[])
                                                                     with ordinality u(x, n)
                                                     order by n desc limit %s) k)
                      where session_id = %s""", (list(ids), INJECTED_KEEP, sid))
    conn.commit()


def on_user_prompt(mc, conn, inp, path, sid):
    if not inject_enabled(path, mc):
        return ''
    notes, parts = [], []
    text, note, pending = post_compact_state(mc, conn, inp, path, sid)
    if text:
        parts.append(text)
    if note:
        notes.append(note)
    if pending:
        clear_injected(conn, sid)            # 요약 뒤 → 선주입 기록 비움
    rel_ids = []
    try:
        rel, rel_note, rel_ids = preinject(mc, conn, inp, path, sid)
    except Exception as e:   # 선주입 오류가 state · 알림을 막지 않게
        rel, rel_note = '', f'선주입 오류 {type(e).__name__}'
        log_error(f'선주입: {type(e).__name__}: {e}')
        try:
            conn.rollback()
        except Exception:
            pass
    if rel:
        parts.append(rel)
    if rel_note:
        notes.append(rel_note)
    try:
        box = mc.inbox_take(conn, path, sid)
    except Exception as e:   # 알림 오류가 state 주입을 막지 않게
        box = ''
        log_error(f'inbox take: {type(e).__name__}: {e}')
        notes.append(f'알림 오류 {type(e).__name__}')
        try:
            conn.rollback()
        except Exception:
            pass
    if box:
        parts.append(box)
        notes.append(f'알림 {len(box)}자')
    if text:                                  # 요약 뒤 상태 주입에 보인 일은 아래 한 줄에서 다시 붙이지 않게
        x = mark_state_tasks(mc, conn, text, sid)
        if x:
            notes.append(x.lstrip(' ·'))
    tx, tnote = task_lines(mc, conn, inp, path, sid)
    if tx:
        parts.append(tx)
    if tnote:
        notes.append(tnote)
    emit_context('UserPromptSubmit', '\n\n'.join(parts))
    if pending:
        mark_injected(conn, sid)
    if rel_ids:
        save_injected(conn, sid, rel_ids)
    return ' · '.join(notes)


TASK_WAKE_RETRY_S = 0.3       # 신호가 일 넣기보다 먼저 닿았을 때(같은 응답의 도구 호출 순서) 한 번 더 볼 때까지
TASK_WAKE_RETRY_LATEST = 1.0  # 이 초가 지났으면 다시 보지 않는다


def task_lines(mc, conn, inp, path, sid):
    """13절: 받는 path 의 새 일 — 신호(task#N)로 깨운 입력이면 그 본문을 붙이고 가져감, 아니면 한 줄
    `[memdb 일 N건 — …]`. 보낸 path 의 끝남 · 질문 한 줄 `[memdb 일 끝 N건 — …]`. 같은 일은 한 번만. 오류는 기록만.
    반환 (글, 설명)."""
    prompt = inp.get('prompt') or ''
    out, notes, rnote = [], [], ''
    try:                                   # 0.8.1: 다른 기기 rc 글 → 이 DB 의 일 · 한 줄 보고 → 보낸 일에 적기
        rtext, rnote = mc.rc_inbound(conn, path, sid, prompt)
        if rtext:
            out.append(rtext)
        if rnote:
            notes.append(rnote)
    except Exception as e:
        log_error(f'rc 일: {type(e).__name__}: {e}')
        notes.append(f'rc 오류 {type(e).__name__}')
        try:
            conn.rollback()
        except Exception:
            pass
    try:
        text, dids, tids = mc.task_inbound(conn, path, sid, prompt)
        woke = (('<cross-session-message' in prompt and ('task#' in prompt or 'memdb' in prompt) and not rnote)
                or mc.is_dispatch_wake(prompt))
        if not text and woke and elapsed() < TASK_WAKE_RETRY_LATEST:
            time.sleep(TASK_WAKE_RETRY_S)
            text, dids, tids = mc.task_inbound(conn, path, sid, prompt)
        if text:
            out.append(text)
            notes.append(f'일 {len(dids)}건' + (f'(본문 {len(tids)})' if tids else '') + f' {len(text)}자')
    except Exception as e:
        log_error(f'일 붙이기: {type(e).__name__}: {e}')
        notes.append(f'일 오류 {type(e).__name__}')
        try:
            conn.rollback()
        except Exception:
            pass
    try:
        line, rids = mc.task_outbound(conn, path)
        if line:
            out.append(line)
            notes.append(f'일 끝 {len(rids)}건')
    except Exception as e:
        log_error(f'일 끝 알림: {type(e).__name__}: {e}')
        notes.append(f'일 끝 오류 {type(e).__name__}')
        try:
            conn.rollback()
        except Exception:
            pass
    return '\n'.join(out), ' · '.join(notes)


# ---------------------------------------------------------------- 본체

def resolve_session_path(mc, conn, inp):
    """세션 path: 이미 적힌 값 → CLAUDE_PROJECT_DIR(연 폴더) → cwd 순.

    연 폴더는 그 폴더 그대로(dir_to_ltree) 쓴다 — 조상의 claude-sessions 로 올라가지 않는다. 그래야
    claude-sessions 가 없는 하위 폴더(예: proj/client)에서 연 세션이 ws.proj 에 섞이지 않는다. cwd 대체
    (CLAUDE_PROJECT_DIR 없음)는 가장 가까운 claude-sessions 를 쓴다(Claude Code 는 훅에 늘 CLAUDE_PROJECT_DIR 를 준다).
    """
    if conn is not None:
        r = session_row(conn, inp.get('session_id'))
        if r and r[0]:
            return r[0]
    pd = os.environ.get('CLAUDE_PROJECT_DIR')
    if pd and os.path.isdir(pd):
        return mc.dir_to_ltree(pd)
    return mc.path_for_cwd(inp.get('cwd') or os.getcwd())


def run(inp):
    ev = inp.get('hook_event_name') or ''
    sid = inp.get('session_id') or None
    import memdb_core as mc

    pre_path = resolve_session_path(mc, None, inp)
    pilot_guess = in_pilot(pre_path, mc)

    # PreCompact: 요약 지시는 DB 와 무관하게 먼저 낸다(범위 안일 때만)
    if ev == 'PreCompact' and pilot_guess:
        sys.stdout.write(SUMMARY_INSTRUCTION + '\n')
        sys.stdout.flush()

    try:
        conn = get_conn(mc, autostart=pilot_guess and ev in ('SessionStart', 'PreCompact'))
    except mc.MemdbError as e:
        log_error(f'DB 접속 실패: {e}')
        return
    try:
        note, ok = '', True
        try:
            path = resolve_session_path(mc, conn, inp)
            if not in_pilot(path, mc):
                note = f'범위 밖 {path}'
            else:
                touch_session(conn, sid, path, inp.get('cwd'), inp.get('transcript_path'),
                              ended=ev == 'SessionEnd', event=ev, mc=mc, source=inp.get('source'),
                              receiver=inject_enabled(path, mc))
                if ev == 'SessionStart':
                    note = on_session_start(mc, conn, inp, path, sid)
                elif ev == 'PreCompact':
                    if path != pre_path and not pilot_guess:
                        sys.stdout.write(SUMMARY_INSTRUCTION + '\n')
                        sys.stdout.flush()
                    hint = topic_hint_line(mc, conn, path)
                    note = extract_locked(mc, conn, inp, path, sid)
                    if hint:
                        note = f'트랙 줄 {hint}자 · ' + note
                    unc = unconfirmed_after(mc, conn, sid)
                    if unc:
                        note += ' · ' + unc
                elif ev in ('Stop', 'SessionEnd'):
                    note = extract_locked(mc, conn, inp, path, sid,    # stdout 은 내지 않는다
                                          keep_cut=ev == 'SessionEnd')
                    if ev == 'SessionEnd':
                        unc = unconfirmed_after(mc, conn, sid, final=True)
                        note += f' · 예산 {HARD_LIMIT:.2f}s' + (' · ' + unc if unc else '')
                elif ev == 'PostCompact':
                    note, ok = on_post_compact(mc, conn, inp, path, sid)
                    if not ok:
                        log_error(note)
                elif ev == 'UserPromptSubmit':
                    note = on_user_prompt(mc, conn, inp, path, sid)
                note = (f'{path} · ' + note) if note else path
        except Exception as e:
            ok = False
            note = f'{type(e).__name__}: {e}'
            log_error(note)
            try:
                conn.rollback()
            except Exception:
                pass
        record_event(conn, inp, ok, note)
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 백그라운드 (12절 3·4)

def _bg_conn(mc):
    return mc.connect(autostart=False, connect_timeout=5, statement_timeout_ms=BG_STATEMENT_MS)


def _bg_lock(conn, key):
    """세션 advisory lock — 못 잡으면 False(같은 일이 이미 도는 중). 연결이 끊기면 서버가 푼다."""
    with conn.cursor() as c:
        c.execute('select pg_try_advisory_lock(%s, hashtext(%s))', (BG_LOCK_NS, key))
        got = c.fetchone()[0]
    conn.commit()
    return got


def bg_hygiene(mc, conn):
    """범위 안 루트 path 마다 hygiene → inbox(볼 것이 있을 때만). 아래 루트(ws 에 대해 ws.proj 등)는 그 루트가 따로 본다."""
    roots = mc.hygiene_roots(ROOTS_FILE)
    notes = []
    for p in roots:
        excl = [q for q in roots if q != p and q.startswith(p + '.')]
        lines, cnt = mc.hygiene(conn, p, exclude=excl)
        r = mc.hygiene_to_inbox(conn, p, lines, cnt)
        notes.append(f'{p} ' + (f'inbox#{r[1]}' if r else '없음'))
    mc.meta_set(conn, 'last_hygiene_at', _dt.datetime.now().astimezone().isoformat(timespec='seconds'))
    return '위생 ' + ' · '.join(notes)


def bg_catchup(mc, conn, path, cur_sid):
    """같은 path 의 덜 뽑힌 세션(extract_cut, 최근 3일, 지금 세션 빼고)을 끝까지 뽑고, 끝난 세션(ended_at)이면 뜻 후보도."""
    with conn.cursor() as c:
        c.execute("""select session_id, transcript from mem.sessions
                     where path = %s::ltree and session_id <> %s and extract_cut
                       and last_seen_at > now() - make_interval(days => %s)
                     order by last_seen_at""", (path, cur_sid or '', CATCHUP_DAYS))
        rows = c.fetchall()
    conn.rollback()
    notes = []
    for sid, tp in rows:
        if elapsed() > READ_BUDGET:
            notes.append('시간 상한 — 나머지는 다음에')
            break
        inp = {'transcript_path': tp, 'session_id': sid}
        with conn.cursor() as c:
            c.execute('select ended_at is not null from mem.sessions where session_id = %s', (sid,))
            ended = (c.fetchone() or [False])[0]
        conn.rollback()
        # 끝난 세션은 뜻 후보까지 끝나야 extract_cut 을 false 로(추출만 끝나고 후보가 건너뛰어진 SessionEnd 도 여기서)
        r = extract_locked(mc, conn, inp, path, sid, keep_cut=ended)
        unc = unconfirmed_after(mc, conn, sid, final=True) if ended else ''
        notes.append(f'{sid[:12]}: {r}' + (f' · {unc}' if unc else ''))
    return f'따라잡기 {len(rows)}세션 — ' + ' | '.join(notes)


def bg_main(argv):
    """--bg hygiene SID | --bg catchup PATH SID. SessionStart 가 분리해 띄운다(훅 시간에 들어가지 않음). 잠금으로 하나만."""
    global HARD_LIMIT, READ_BUDGET, FLUSH_STOP, WRITE_STOP, WORK_BUDGET
    HARD_LIMIT, READ_BUDGET, FLUSH_STOP, WRITE_STOP, WORK_BUDGET = BG_LIMIT, BG_LIMIT - 30, BG_LIMIT - 20, \
        BG_LIMIT - 10, 5.0
    t = threading.Timer(HARD_LIMIT, _watchdog)
    t.daemon = True
    t.start()
    what = argv[0] if argv else ''
    _ctx['event'] = f'bg-{what}'
    _ctx['session'] = argv[-1] if len(argv) >= 2 and argv[-1] != '-' else ''   # 띄운 세션(기록용)
    inp = {'hook_event_name': f'bg-{what}', 'session_id': _ctx['session'] or None}
    import memdb_core as mc
    conn = _bg_conn(mc)
    ok, note = True, ''
    try:
        try:
            if what == 'hygiene':
                note = bg_hygiene(mc, conn) if _bg_lock(conn, 'hygiene') else '잠금 못 잡음 — 이미 도는 중, 건너뜀'
            elif what == 'catchup' and len(argv) >= 2:
                path = argv[1]
                note = (bg_catchup(mc, conn, path, _ctx['session'] or None)
                        if _bg_lock(conn, 'catchup:' + path) else '잠금 못 잡음 — 이미 도는 중, 건너뜀')
            else:
                ok, note = False, f'알 수 없는 --bg {argv}'
        except Exception as e:
            ok, note = False, f'{type(e).__name__}: {e}'
            log_error(note)
            try:
                conn.rollback()
            except Exception:
                pass
        record_event(conn, inp, ok, note)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def sessionend_budget():
    """12절 4: SessionEnd 시간 예산(초). env 에 …SESSIONEND_HOOKS_TIMEOUT_MS 가 있으면 그 값 − 0.3초(0.3–1.9 안),
    없으면 1.2초."""
    for k, v in os.environ.items():
        if k.endswith('SESSIONEND_HOOKS_TIMEOUT_MS'):
            try:
                return min(1.9, max(0.3, float(v) / 1000.0 - SESSIONEND_MARGIN))
            except ValueError:
                break
    return SESSIONEND_BUDGET


def set_budget(total):
    """한 번 실행의 시간 상한을 total 초로 줄이고 읽기 · 쓰기 예산을 그에 맞춘다(SessionEnd)."""
    global HARD_LIMIT, READ_BUDGET, FLUSH_STOP, WRITE_STOP, WORK_BUDGET
    HARD_LIMIT = total
    READ_BUDGET = max(total - 0.45, 0.1)
    FLUSH_STOP = max(total - 0.3, 0.15)
    WRITE_STOP = max(total - 0.12, 0.2)
    WORK_BUDGET = min(WORK_BUDGET, max(total - 0.4, 0.1))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--bg':
        try:
            bg_main(sys.argv[2:])
        except BaseException as e:   # noqa: BLE001
            if not isinstance(e, SystemExit):
                log_error(f'bg {type(e).__name__}: {e}')
        os._exit(0)
    t = threading.Timer(HARD_LIMIT, _watchdog)
    t.daemon = True
    t.start()
    inp = read_input()
    _ctx['event'] = inp.get('hook_event_name') or ''
    _ctx['session'] = inp.get('session_id') or ''
    _ctx['cwd'] = inp.get('cwd') or ''
    if _ctx['event'] == 'SessionEnd':      # 12절 4: SessionEnd 전용 예산 — 감시 타이머도 그에 맞춰 다시 건다
        t.cancel()
        set_budget(sessionend_budget())
        t = threading.Timer(max(HARD_LIMIT - elapsed(), 0.05), _watchdog)
        t.daemon = True
        t.start()
    try:
        run(inp)
    except BaseException as e:   # noqa: BLE001 — 무엇이든 막지 않는다
        if not isinstance(e, SystemExit):
            log_error(f'{type(e).__name__}: {e}')
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)


if __name__ == '__main__':
    main()
