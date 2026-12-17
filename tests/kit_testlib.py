"""시험 공용 — 임시 DB 만들기 · 지우기, 접속 문자열.

시험은 실제 DB 를 건드리지 않는다: 관리 접속(MEMDB_TEST_ADMIN_DSN, 기본 "dbname=postgres" — libpq 기본값 ·
PGHOST 등 환경 변수를 따른다)으로 `claude_mem_kittest_<pid>_<임의>` DB 를 만들고, 끝나면 DROP 한다.
그 역할에 CREATEDB 권한이 있어야 한다.

예: MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres" python3 tests/test_memdb.py
"""

import os
import subprocess
import uuid

import psycopg2
import psycopg2.extensions

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
SCHEMA = os.path.join(KIT, 'sql', 'schema.sql')
ADMIN_DSN = os.environ.get('MEMDB_TEST_ADMIN_DSN') or 'dbname=postgres'
DB_PREFIX = 'claude_mem_kittest_'


def new_db_name(tag=''):
    return f'{DB_PREFIX}{tag}{os.getpid()}_{uuid.uuid4().hex[:6]}'


def dsn_for(dbname, base=None):
    return psycopg2.extensions.make_dsn(base or ADMIN_DSN, dbname=dbname)


def _admin():
    c = psycopg2.connect(ADMIN_DSN)
    c.autocommit = True
    return c


def create_db(dbname, schema=True):
    """빈 DB 를 만들고(schema=True 면 sql/schema.sql 적용) 그 DSN 을 돌려준다."""
    assert dbname.startswith(DB_PREFIX), dbname
    c = _admin()
    try:
        with c.cursor() as cur:
            cur.execute(f'create database "{dbname}"')
    finally:
        c.close()
    dsn = dsn_for(dbname)
    if schema:
        p = subprocess.run(['psql', '-d', dsn, '-v', 'ON_ERROR_STOP=1', '-q', '-f', SCHEMA],
                           capture_output=True, text=True)
        if p.returncode != 0:
            drop_db(dbname)
            raise RuntimeError(f'schema 적용 실패: {p.stderr[-500:]}')
    return dsn


def drop_db(dbname):
    """시험 DB 지우기(이름이 claude_mem_kittest_ 로 시작할 때만). 남은 접속은 끊는다."""
    if not dbname or not dbname.startswith(DB_PREFIX):
        return
    c = _admin()
    try:
        with c.cursor() as cur:
            cur.execute('select pg_terminate_backend(pid) from pg_stat_activity where datname = %s '
                        'and pid <> pg_backend_pid()', (dbname,))
            cur.execute(f'drop database if exists "{dbname}"')
    finally:
        c.close()


def db_exists(dbname):
    c = _admin()
    try:
        with c.cursor() as cur:
            cur.execute('select 1 from pg_database where datname = %s', (dbname,))
            return cur.fetchone() is not None
    finally:
        c.close()
