"""memdb 배달원(dispatcher) — 모델이 아닌 상주 스크립트(docs/DESIGN.md 13절, 판 0.8.1).

허브(여러 방에 일을 나눠 주는 세션)는 `memdb task put --batch` 로 일을 넣기만 하고 깨우기는 하지 않는다. 배달원이 tasks 의 LISTEN/NOTIFY 를 받아
- 받는 방(path)이 쉬면 그 방의 입력 경로(MEMDB_WAKE_CMD 틀 + conf/wake_targets 의 깨울곳)로 `[memdb 일 N건 — task#12 …]`
  한 줄을 넣어 깨운다(받는 쪽 훅이 본문을 붙인다). 방이 일하는 중(몰입)이면 넣지 않는다 — 다음 입력 때 훅이 붙인다
- 우선순위: urgent 바로 · normal path 별 묶음(기본 120초) · low 안 깨움. urgent 인데 방이 몰입 중이면 허브에 「대기」 한 줄
- 끝남 모아 알리기: 방은 `task done` 만 한다. 배달원이 허브에 `[memdb 일 끝 N건 — …]` 한 줄을 묶어서 넣는다 — 묶음(한 번의
  put)이 다 끝났을 때 또는 10분마다, 실패 · 질문 · 대기는 바로. 허브가 일하는 중이면 넣지 않는다(다음 입력의 훅 한 줄)
- 다시 시작하면 안 배달된 것부터 본다. 30초마다 박동(mem.meta `dispatch_heartbeat:<범위>` — 배달원마다 따로,
  값에 wake on/off · 깨울 수 있는 path 목록 · once 여부. put 은 그 path 를 실제로 깨울 상주 배달원이 있을 때만
  「배달원이 깨움」으로 본다. memdb health 가 보인다). 상주가 끝나면 제 박동을 지운다
- 잠금: 같은 범위(scope)의 배달원은 하나만(세션 advisory lock), 한 path 는 한 번에 한 배달원만(트랜잭션 advisory lock
  + 행 잠금)
설정 MEMDB_WAKE_CMD · 깨울곳(설정 MEMDB_WAKE_TARGETS, 기본 conf/wake_targets) 중 하나라도 없으면 깨우지 않고 쌓기만 한다(다음 입력 때 훅이 붙임). 상주 프로세스가 없는 기기는
배달원 없이 허브가 내장 SendMessage 신호를 쓴다(13절 1).
"""

import datetime as _dt
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import time

import psycopg2

import memdb_config as cfg
import memdb_core as mc

CHANNEL = 'memdb_tasks'
LOCK_NS = 7303            # 범위 잠금(세션) — 훅 백그라운드 7302 와 다른 키
PATH_LOCK_NS = 7304       # path 잠금(트랜잭션)
HEARTBEAT_S = 30
BATCH_S = 120             # normal: 그 방의 가장 오래된 안 깨운 일이 이만큼 기다리면 한 번에 깨움
DONE_EVERY_S = 600        # 허브 끝남 알림: 묶음이 다 안 끝나도 이만큼 지난 끝남은 알림
REWAKE_S = 1800           # 깨웠는데 이만큼 지나도 안 배달됐으면(방이 안 받음) 다시 깨움
WAKE_MAX = 3              # 한 일을 깨우는 횟수 상한 — 깨워도 안 받는 방을 30분마다 끝없이 깨우지 않게(넘으면 쌓기만:
                          # 다음 입력 · 세션을 열 때 훅이 붙인다)
RETRY_S = 60              # 깨우기 명령이 실패한 path 는 이만큼 뒤에 다시
TICK_S = 5                # NOTIFY 가 없어도 이만큼마다 한 번 본다(묶음 시간 · 박동)
WAKE_TIMEOUT_S = 10


def wake_command(tpl, path, target, text):
    """MEMDB_WAKE_CMD 틀의 {path} · {target} · {text} 를 셸 인용해 채운다(한 번에 — 채운 값 안의 {…} 는 다시 안 봄)."""
    vals = {'path': path, 'target': target, 'text': text}
    return re.sub(r'\{(path|target|text)\}', lambda m: shlex.quote(vals[m.group(1)]), tpl)


def room_state(conn, path):
    """그 path 의 방 상태: idle(살아 있는 세션이 쉼) · busy(하나라도 일하는 중 — 몰입) · none(열린 세션 없음 · 모름).
    살아 있는지 모르는(pid 기록 없음) 세션도 끝남 기록이 없으면 본다."""
    rows = [d for d in mc.who_rows(conn, path) if d['alive'] is not False]
    if any(d['state'] in ('일함', '일함?') for d in rows):
        return 'busy'
    if any(d['state'] == '쉼' for d in rows):
        return 'idle'
    return 'none'


class Dispatcher:

    def __init__(self, conn, scope=None, wake_cmd=None, targets=None, batch_s=BATCH_S, done_every_s=DONE_EVERY_S,
                 rewake_s=REWAKE_S, dry_run=False, log=None, now=None, once=False, wake_max=WAKE_MAX):
        self.conn = conn
        self.scope = scope
        self.once = once                  # --once(시험 · cron): 박동에 mode=once — put 은 살아 있는 배달원으로 보지 않음
        self.wake_cmd = wake_cmd if wake_cmd is not None else (cfg.get('MEMDB_WAKE_CMD') or None)
        self.targets = mc.read_wake_targets() if targets is None else targets
        self.batch_s = batch_s
        self.done_every_s = done_every_s
        self.rewake_s = rewake_s
        self.wake_max = wake_max
        self.dry_run = dry_run
        self.log = log or (lambda s: None)
        self._now = now                   # 시험용: 지금 시각을 돌려주는 함수
        self.fail_until = {}
        self.last_hb = 0.0

    def now(self):
        return self._now() if self._now else _dt.datetime.now(_dt.timezone.utc)

    # ---- 박동
    def heartbeat(self, force=False):
        t = time.monotonic()
        if not force and t - self.last_hb < HEARTBEAT_S:
            return
        self.last_hb = t
        if self.dry_run:
            return
        mc.meta_set(self.conn, mc.dispatch_hb_key(self.scope),
                    mc.dispatch_hb_value(os.getpid(), self.scope, bool(self.wake_cmd), self.targets, self.once))

    def heartbeat_clear(self):
        """끝날 때(상주) 내 박동을 지운다 — put 이 바로 신호 방식으로 돌아가게. 실패해도 그만(90초 뒤 멈춤으로 보임)."""
        if self.dry_run or self.once:
            return
        try:
            self.conn.rollback()
            with self.conn.cursor() as c:
                c.execute('delete from mem.meta where key = %s and value like %s',
                          (mc.dispatch_hb_key(self.scope), f'pid={os.getpid()} %'))
            self.conn.commit()
        except psycopg2.Error:
            pass

    # ---- 깨우기
    def _run(self, path, text):
        target = self.targets.get(path)
        if not self.wake_cmd or not target:
            return None, '깨울곳 없음 — 쌓기만'
        cmd = wake_command(self.wake_cmd, path, target, text)
        if self.dry_run:
            return True, f'(시험) {cmd}'
        try:
            p = subprocess.run(cmd, shell=True, capture_output=True, timeout=WAKE_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f'{type(e).__name__}: {e}'
        if p.returncode != 0:
            return False, f'rc={p.returncode} {mc.clip(mc.one_line(p.stderr.decode("utf-8", "replace")), 120)}'
        return True, 'ok'

    def _scope_sql(self, col):
        return (f' and {col} <@ %s::ltree', [self.scope]) if self.scope else ('', [])

    def wake_rooms(self):
        """안 배달된(open · delivered_at 없음 · db) 일을 방마다 본다(깨운 횟수 wake_max 에 닿은 일은 빼고 — 쌓기만).
        반환 한 줄 설명 목록."""
        now = self.now()
        sq, sp = self._scope_sql('to_path')
        with self.conn.cursor() as c:
            c.execute(f"""select id, to_path::text, priority, created_at, woken_at, waited_at from mem.tasks
                           where status = 'open' and transport = 'db' and delivered_at is null
                             and priority <> 'low' and wake_n < %s{sq}
                           order by to_path, id""", [self.wake_max] + sp)
            rows = c.fetchall()
        self.conn.rollback()
        by = {}
        for r in rows:
            by.setdefault(r[1], []).append(r)
        acts = []
        for path, rs in by.items():
            if self.fail_until.get(path, 0) > time.monotonic():
                continue
            pend = [r for r in rs if r[4] is None or (now - r[4]).total_seconds() >= self.rewake_s]
            if not pend:
                continue
            urgent = [r for r in pend if r[2] == 'urgent']
            oldest = min(r[3] for r in pend)
            if not urgent and (now - oldest).total_seconds() < self.batch_s:
                continue                                  # normal: 묶음 시간 기다림
            st = room_state(self.conn, path)
            if st == 'busy':
                newly = [r[0] for r in urgent if r[5] is None]
                if newly and not self.dry_run:
                    with self.conn.cursor() as c:
                        c.execute("""update mem.tasks set waited_at = now() where id = any(%s) and waited_at is null
                                        and status = 'open'""", (newly,))
                    self.conn.commit()
                if newly:
                    acts.append(f'{path} 몰입 중 — 안 깨움, 허브에 대기 {len(newly)}건')
                continue
            if st == 'none':
                continue                                  # 열린 세션 없음 — 쌓아 둠(열면 상태 「받은 일」)
            acts.append(self._wake_path(path, [r[0] for r in pend]))
        return [a for a in acts if a]

    def _wake_path(self, path, ids):
        """한 방 깨우기 — path 잠금 · 행 잠금 뒤 아직 안 배달됐고 안 깨운(또는 rewake_s 지난) 것만, 명령이 되면 woken_at.
        woken_at 을 잠금 뒤에 다시 보는 것은 범위가 겹치는 배달원 둘(예: 상주 --scope ws.proj 와 범위 없는 --once)이
        같은 일을 읽은 뒤 차례로 path 잠금을 잡아 같은 방을 두 번 깨우지 않게 하려는 것이다."""
        cutoff = self.now() - _dt.timedelta(seconds=self.rewake_s)
        c = self.conn.cursor()
        try:
            c.execute('select pg_try_advisory_xact_lock(%s, hashtext(%s))', (PATH_LOCK_NS, path))
            if not c.fetchone()[0]:
                self.conn.rollback()
                return f'{path} 다른 배달원이 보는 중 — 건너뜀'
            c.execute("""select id from mem.tasks where id = any(%s) and status = 'open' and delivered_at is null
                            and (woken_at is null or woken_at <= %s) and wake_n < %s
                          order by id for update skip locked""", (ids, cutoff, self.wake_max))
            ids = [r[0] for r in c.fetchall()]
            if not ids:
                self.conn.rollback()
                return None
            text = mc.clip(f'[memdb 일 {len(ids)}건 — ' + ' '.join(f'task#{i}' for i in ids), mc.TASK_LINE_MAX - 1) + ']'
            ok, why = self._run(path, text)
            if ok is None:
                self.conn.rollback()
                return None
            if not ok:
                self.conn.rollback()
                self.fail_until[path] = time.monotonic() + RETRY_S
                self.log(f'깨우기 실패 {path}: {why}')
                return f'{path} 깨우기 실패 — {why}'
            if not self.dry_run:
                c.execute('update mem.tasks set woken_at = now(), wake_n = wake_n + 1 where id = any(%s)', (ids,))
                self.conn.commit()
            else:
                self.conn.rollback()
            return f'{path} 깨움 {" ".join(f"task#{i}" for i in ids)}'
        finally:
            c.close()

    # ---- 허브에 끝남 묶음 알림
    def notify_hubs(self):
        now = self.now()
        sq, sp = self._scope_sql('from_path')
        with self.conn.cursor() as c:
            c.execute(f"""select distinct from_path::text from mem.tasks
                           where from_path is not null and transport = 'db'
                             and ((reported_at is null and (status in ('done', 'failed') or asked_at is not null))
                                  or (waited_at is not null and wait_reported_at is null
                                      and status in ('open', 'taken'))){sq}""", sp)
            hubs = [r[0] for r in c.fetchall()]
        self.conn.rollback()
        acts = []
        for hub in hubs:
            if hub not in self.targets or not self.wake_cmd:
                continue                                  # 허브 깨울곳 없음 — 다음 입력의 훅 한 줄로
            if self.fail_until.get(hub, 0) > time.monotonic():
                continue
            a = self._notify_hub(hub, now)
            if a:
                acts.append(a)
        return acts

    def _notify_hub(self, hub, now):
        if room_state(self.conn, hub) != 'idle':
            return None                                   # 허브가 일하는 중 · 없음 — 다음 입력의 훅 한 줄로
        c = self.conn.cursor()
        try:
            c.execute('select pg_try_advisory_xact_lock(%s, hashtext(%s))', (PATH_LOCK_NS, hub))
            if not c.fetchone()[0]:
                self.conn.rollback()
                return None
            rows = mc._hub_rows(c, [hub])
            if not rows:
                self.conn.rollback()
                return None
            urgent = [r for r in rows if r[10] or (r[9] and (r[1] == 'failed' or r[1] not in ('done', 'failed')))]
            done = [r for r in rows if r[9] and r[1] == 'done']
            ready = bool(urgent)
            if not ready and done:
                batches = sorted({r[6] for r in done if r[6]})
                if batches:
                    c.execute("""select batch_id, bool_and(status in ('done', 'failed', 'cancelled')) from mem.tasks
                                  where batch_id = any(%s) group by batch_id""", (batches,))
                    if any(fin for _b, fin in c.fetchall()):
                        ready = True
                if not ready and any(r[7] and (now - r[7]).total_seconds() >= self.done_every_s for r in done):
                    ready = True
                if not ready and any(not r[6] for r in done):
                    ready = True                          # 묶음 번호 없는 옛 일은 바로
            if not ready:
                self.conn.rollback()
                return None
            line, n = mc.hub_report_line(rows)
            ok, why = self._run(hub, line)
            if not ok:
                self.conn.rollback()
                if ok is False:
                    self.fail_until[hub] = time.monotonic() + RETRY_S
                    self.log(f'허브 알림 실패 {hub}: {why}')
                    return f'{hub} 허브 알림 실패 — {why}'
                return None
            if self.dry_run:
                self.conn.rollback()
            else:
                mc._mark_hub_reported(c, rows[:n])
                self.conn.commit()
            return f'{hub} 허브 알림 {n}건'
        finally:
            c.close()

    def tick(self):
        self.heartbeat()
        acts = self.wake_rooms()
        acts += self.notify_hubs()
        return acts


def try_scope_lock(conn, scope):
    with conn.cursor() as c:
        c.execute('select pg_try_advisory_lock(%s, hashtext(%s))', (LOCK_NS, 'dispatch:' + (scope or '*')))
        got = c.fetchone()[0]
    conn.commit()
    return got


def run(scope=None, once=False, wake_cmd=None, targets_file=None, batch_s=BATCH_S, done_every_s=DONE_EVERY_S,
        tick_s=TICK_S, dry_run=False, out=None):
    """배달원 본체. once 면 한 번 보고 끝(시험 · cron). 반환 종료 코드(2 = 잠금 못 잡음)."""
    out = out or (lambda s: print(s, flush=True))
    conn = mc.connect(autostart=False)
    try:
        if not try_scope_lock(conn, scope):
            out(f'배달원: 잠금 못 잡음 — 범위 {scope or "전체"} 의 배달원이 이미 돎')
            return 2
        targets = mc.read_wake_targets(targets_file) if targets_file else None
        d = Dispatcher(conn, scope=scope, wake_cmd=wake_cmd, targets=targets, batch_s=batch_s,
                       done_every_s=done_every_s, dry_run=dry_run, once=once,
                       log=lambda s: out(f'{_dt.datetime.now():%H:%M:%S} {s}'))
        if not d.wake_cmd or not d.targets:
            out('배달원: MEMDB_WAKE_CMD 또는 깨울곳 파일(MEMDB_WAKE_TARGETS)이 없음 — 깨우지 않고 쌓기만(다음 입력 때 훅이 붙임) · '
                '박동은 wake=off 로 적어 put 이 신호 방식으로 남게 함')
        d.heartbeat(force=True)
        for a in d.tick():                    # 시작할 때 안 배달된 것부터
            out(a)
        if once:
            return 0
        try:
            signal.signal(signal.SIGTERM, _term)   # 끌 때도 박동을 지우게(finally 를 거치게)
        except ValueError:
            pass                                   # 주 스레드가 아님(시험)
        try:
            _serve(conn, d, tick_s, out)
        finally:
            d.heartbeat_clear()
    except KeyboardInterrupt:
        return 0
    finally:
        conn.close()


def _term(_sig, _frame):
    raise KeyboardInterrupt


def _serve(conn, d, tick_s, out):
    """상주 반복(LISTEN · tick) — 돌아오지 않는다. KeyboardInterrupt 는 부른 쪽이 받는다."""
    def _listen():
        lc = mc.connect(autostart=False)
        lc.autocommit = True
        with lc.cursor() as c:
            c.execute(f'listen {CHANNEL}')
        return lc

    lconn = _listen()
    try:
        while True:
            try:
                r, _w, _x = select.select([lconn], [], [], tick_s)
                if r:
                    lconn.poll()
                    lconn.notifies.clear()
            except (psycopg2.Error, OSError, ValueError) as e:
                # DB 재시작 등으로 LISTEN 연결이 끊기면 죽지 않고 다시 붙는다(그동안은 tick 주기로만 돈다)
                out(f'배달원: 알림 연결 끊김 — {mc._first_line(e)} (다시 붙음)')
                try:
                    lconn.close()
                except psycopg2.Error:
                    pass
                time.sleep(min(tick_s, 5))
                try:
                    lconn = _listen()
                except (psycopg2.Error, mc.MemdbError) as e2:
                    out(f'배달원: 다시 붙지 못함 — {mc._first_line(e2)} (다음 차례에 다시)')
                    lconn = None
                if lconn is None:
                    while lconn is None:
                        time.sleep(tick_s)
                        try:
                            lconn = _listen()
                        except (psycopg2.Error, mc.MemdbError):
                            pass
                    try:
                        conn.rollback()
                    except psycopg2.Error:
                        pass
            try:
                for a in d.tick():
                    out(f'{_dt.datetime.now():%H:%M:%S} {a}')
            except psycopg2.Error as e:
                out(f'배달원: DB 오류 — {mc._first_line(e)} (다음 차례에 다시)')
                try:
                    conn.rollback()
                except psycopg2.Error:
                    pass
    finally:
        lconn.close()


if __name__ == '__main__':
    sys.exit(run())
