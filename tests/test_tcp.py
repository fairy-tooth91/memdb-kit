#!/usr/bin/env python3
"""K4 — DSN(TCP) 접속으로도 CLI · 훅이 동작하는가.

두 가지 방법 중 하나로 TCP 접속을 만든다:
1. MEMDB_TEST_TCP_ADMIN_DSN 이 있으면 그 서버(예 "host=127.0.0.1 port=5432 dbname=postgres user=me")에 TCP 로 직접.
2. 없으면, 관리 접속(MEMDB_TEST_ADMIN_DSN)이 유닉스 소켓일 때 이 시험 프로세스 안에 127.0.0.1 임의 포트 → 그 소켓
   으로 넘기는 작은 중계(forwarder)를 띄운다. memdb CLI · 훅은 "host=127.0.0.1 port=…" DSN 으로 TCP 접속을 한다
   (서버 설정은 바꾸지 않는다 — 서버 쪽에서는 소켓 접속으로 보인다). 중계를 거친 접속 수로 TCP 를 썼는지 확인한다.
둘 다 안 되면 건너뛴다.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kit_testlib as kt  # noqa: E402

import psycopg2.extensions  # noqa: E402

KIT = kt.KIT
PY = sys.executable


class Forwarder:
    """127.0.0.1:임의 포트 → 유닉스 소켓. 접속마다 스레드 두 개로 양방향 복사."""

    def __init__(self, unix_path):
        self.unix_path = unix_path
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(('127.0.0.1', 0))
        self.srv.listen(64)
        self.port = self.srv.getsockname()[1]
        self.accepted = 0
        self.stop = False
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while not self.stop:
            try:
                c, _a = self.srv.accept()
            except OSError:
                return
            self.accepted += 1
            try:
                u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                u.connect(self.unix_path)
            except OSError:
                c.close()
                continue
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self.pump, args=(a, b), daemon=True).start()

    @staticmethod
    def pump(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def close(self):
        self.stop = True
        self.srv.close()


def unix_socket_of(dsn):
    d = psycopg2.extensions.parse_dsn(dsn)
    host = d.get('host') or os.environ.get('PGHOST') or ''
    if not host.startswith('/'):
        return None
    return os.path.join(host, f'.s.PGSQL.{d.get("port") or os.environ.get("PGPORT") or 5432}')


class TcpDsn(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.fwd = None
        tcp_admin = os.environ.get('MEMDB_TEST_TCP_ADMIN_DSN')
        cls.db = kt.new_db_name('tcp_')
        if tcp_admin:
            kt.ADMIN_DSN = tcp_admin
            kt.create_db(cls.db)
            cls.dsn = kt.dsn_for(cls.db)
            cls.how = f'TCP 직접({psycopg2.extensions.parse_dsn(tcp_admin).get("host")})'
        else:
            sock = unix_socket_of(kt.ADMIN_DSN)
            if not sock or not os.path.exists(sock):
                raise unittest.SkipTest('TCP 서버도(MEMDB_TEST_TCP_ADMIN_DSN) 유닉스 소켓 관리 접속도 없음')
            kt.create_db(cls.db)
            cls.fwd = Forwarder(sock)
            cls.dsn = f'host=127.0.0.1 port={cls.fwd.port} dbname={cls.db} connect_timeout=5'
            user = psycopg2.extensions.parse_dsn(kt.ADMIN_DSN).get('user')
            if user:
                cls.dsn += f' user={user}'
            cls.how = f'127.0.0.1:{cls.fwd.port} → {sock} 중계'
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix='memdbkit-tcp-'))
        cls.ws = os.path.join(cls.tmp, 'Workspace')
        cls.proj = os.path.join(cls.ws, 'proj')
        os.makedirs(cls.proj)
        cls.roots = os.path.join(cls.tmp, 'memdb_roots')
        with open(cls.roots, 'w') as f:
            f.write(f'{cls.ws}/**\n')
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(('MEMDB_', 'CLAUDE_', 'PG'))}
        cls.env.update({'MEMDB_HOME': os.path.join(cls.tmp, 'mh'), 'MEMDB_CONF': os.path.join(cls.tmp, 'none.conf'),
                        'MEMDB_DSN': cls.dsn, 'MEMDB_WORKSPACE': cls.ws, 'MEMDB_ROOTS_FILE': cls.roots,
                        'MEMDB_INJECT': '1', 'MEMDB_LOG_DIR': os.path.join(cls.tmp, 'log'),
                        'MEMDB_BACKUP_DIR': os.path.join(cls.tmp, 'backup')})
        print(f'\n[TCP 시험: {cls.how} · DB {cls.db}]', file=sys.stderr)

    @classmethod
    def tearDownClass(cls):
        if cls.fwd:
            cls.fwd.close()
        kt.drop_db(cls.db)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def memdb(self, *args, stdin=None):
        p = subprocess.run([PY, os.path.join(KIT, 'bin', 'memdb'), *args], input=(stdin or '').encode(),
                           capture_output=True, env=self.env, cwd=self.proj, timeout=60)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def hook(self, inp):
        env = dict(self.env, CLAUDE_PROJECT_DIR=self.proj)
        p = subprocess.run([PY, os.path.join(KIT, 'hooks', 'memdb_hook.py')], input=json.dumps(inp).encode(),
                           capture_output=True, env=env, cwd=self.proj, timeout=15)
        self.assertEqual(p.returncode, 0)
        return p.stdout.decode('utf-8', 'replace')

    def test_cli_and_hook_over_tcp(self):
        n0 = self.fwd.accepted if self.fwd else None
        rc, out, err = self.memdb('health')
        self.assertEqual(rc, 0, out + err)
        self.assertIn('PG: 접속 됨', out)
        self.assertIn('host=127.0.0.1' if self.fwd else 'host=', out)
        rc, out, err = self.memdb('add', '--kind', 'decision', '--title', 'TCP 시험 결정 kqtcp — 이유: 원격 — 정한 사람: 사용자')
        self.assertEqual(rc, 0, err)
        rc, out, err = self.memdb('find', 'kqtcp')
        self.assertEqual(rc, 0, err)
        self.assertIn('TCP 시험 결정', out)
        rc, out, err = self.memdb('wrap', '--path', 'ws.proj', stdin='## 현재 상태\n- TCP 상태\n## 할 일\n- TCP 할 일\n')
        self.assertEqual(rc, 0, err)
        sid = 'kittest-tcp-' + uuid.uuid4().hex[:6]
        base = {'session_id': sid, 'cwd': self.proj}
        out = self.hook(dict(base, hook_event_name='SessionStart', source='startup'))
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertTrue(ctx.startswith('[memdb 상태 — ws.proj · '), ctx[:60])
        self.assertIn('TCP 할 일', ctx)
        self.hook(dict(base, hook_event_name='PostCompact', trigger='auto',
                       compact_summary='요약\n## 현재 상태\n- TCP 요약 뒤 상태\n## 결정\n- 없음\n## 할 일\n- 없음\n## 끝난 일\n- TCP 할 일\n'))
        out = self.hook(dict(base, hook_event_name='UserPromptSubmit', prompt='지난번 kqtcp 결정 어떻게 됐지'))
        ctx = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertIn('TCP 요약 뒤 상태', ctx)
        self.assertIn('[memdb 관련', ctx, '선주입도 TCP 로')
        import psycopg2
        with psycopg2.connect(self.dsn) as c, c.cursor() as cur:
            # 0.7.0: 첫 SessionStart 가 띄우는 백그라운드 위생(bg-hygiene)은 도는 때가 정해지지 않아 빼고 본다
            cur.execute("select event, ok from mem.hook_events where session_id = %s and event not like 'bg-%%' "
                        "order by id", (sid,))
            evs = cur.fetchall()
            cur.execute('select inet_client_addr() is null')       # 중계면 서버는 소켓 접속으로 본다
            via_socket = cur.fetchone()[0]
        self.assertEqual(evs, [('SessionStart', True), ('PostCompact', True), ('UserPromptSubmit', True)])
        if self.fwd:
            self.assertGreaterEqual(self.fwd.accepted - n0, 8, '중계를 거친 TCP 접속 수')
            print(f'  TCP 접속 {self.fwd.accepted - n0}번(중계) · 서버 쪽 소켓 접속으로 보임={via_socket}',
                  file=sys.stderr)

    def test_hook_db_down_tcp(self):
        """닫힌 TCP 포트 — 훅은 2초 안에 exit 0, 오류 로그 한 줄."""
        s = socket.socket()
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        s.close()
        env = dict(self.env, MEMDB_DSN=f'host=127.0.0.1 port={port} dbname=x connect_timeout=1',
                   CLAUDE_PROJECT_DIR=self.proj)
        import time
        t0 = time.monotonic()
        p = subprocess.run([PY, os.path.join(KIT, 'hooks', 'memdb_hook.py')],
                           input=json.dumps({'hook_event_name': 'SessionStart', 'source': 'startup',
                                             'session_id': 'kittest-down', 'cwd': self.proj}).encode(),
                           capture_output=True, env=env, timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertLess(time.monotonic() - t0, 2.0)
        with open(os.path.join(self.tmp, 'log', 'hook-errors.log'), encoding='utf-8') as f:
            last = f.read().splitlines()[-1]
        self.assertIn('DB 접속 실패', last)


if __name__ == '__main__':
    unittest.main()
