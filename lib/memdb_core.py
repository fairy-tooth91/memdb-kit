"""memdb 핵심 함수 — CLI(bin/memdb)와 훅(hooks/memdb_hook.py)이 함께 쓴다.

설계: docs/DESIGN.md (코드 주석의 「N절」은 그 문서의 절 번호). python3.8+ · psycopg2.

훅에서 쓰는 법(예):
    sys.path.insert(0, '<MEMDB_HOME>/lib')
    import memdb_core as mc
    conn = mc.connect(autostart=False)        # 못 붙으면 MemdbError
    path = mc.path_for_cwd(cwd)
    mc.add_item(conn, path, 'raw', '제목', body='...', source='x.jsonl:12')
    text = mc.state_text(conn, path, 4000)    # 없으면 ''
    text = mc.inbox_take(conn, path, session_id)  # 없으면 ''

설정: lib/memdb_config.py (설정 파일 $MEMDB_HOME/conf/memdb.conf 또는 환경 변수).
"""

import datetime as _dt
import difflib
import glob
import hashlib
import json
import os
import re
import subprocess

import psycopg2
import psycopg2.extensions
import psycopg2.extras

import memdb_config as cfg

BASE = cfg.home()
WS = os.path.realpath(cfg.get('MEMDB_WORKSPACE'))
WS_LABEL = cfg.get('MEMDB_WS_LABEL') or 'ws'
DSN = cfg.get('MEMDB_DSN') or ''
PGHOST = cfg.get('MEMDB_PGHOST') or ''
DBNAME_OVERRIDE = cfg.get('MEMDB_DBNAME') or ''
PG_START = cfg.get('MEMDB_PG_START') or ''
BACKUP_DIR = cfg.get('MEMDB_BACKUP_DIR')
BACKUP_KEEP = int(cfg.get('MEMDB_BACKUP_KEEP') or 14)
LINE_MAX = 160

KINDS = ('context', 'done', 'todo', 'decision', 'history', 'fact', 'summary', 'raw')
STATUSES = ('active', 'open', 'done', 'superseded', 'invalid', 'unconfirmed')   # unconfirmed: 12절 2 뜻 후보
# 13절 (0.8.0): open(받을 것) → taken(받는 세션이 가져감) → done · failed. cancelled 는 보낸 쪽이 거둠
TASK_STATUSES = ('open', 'taken', 'done', 'failed', 'cancelled')
TASK_OPEN = ('open', 'taken')
TASK_END = ('done', 'failed', 'cancelled')
# 13절 2단계 (0.8.1): 우선순위(배달원이 깨우는 방식) · 전송 방식(db = 본문은 이 DB, rc = 다른 기기로 압축 본문을 보낸 일,
# rc_in = 다른 기기에서 받은 압축 본문을 이 DB 에 넣은 일)
TASK_PRIORITIES = ('urgent', 'normal', 'low')
TASK_TRANSPORTS = ('db', 'rc', 'rc_in')


class MemdbError(Exception):
    """사용자에게 한 줄로 보여 줄 오류."""


# ---------------------------------------------------------------- 경로

_LABEL_BAD = re.compile(r'[^A-Za-z0-9_-]')


def sanitize_label(name):
    """ltree 라벨로 쓸 수 없는 글자(점 · 공백 · 한글 등)를 '_' 로.

    한글은 이 DB 로케일(ko_KR)에서는 되지만 로케일이 바뀌면 복원이 깨지므로 ASCII 로만 둔다.
    """
    lab = _LABEL_BAD.sub('_', name)[:250]
    return lab or '_'


def dir_to_ltree(d):
    """폴더 → ltree. 워크스페이스 최상위(MEMDB_WORKSPACE) → WS_LABEL(기본 'ws'), 그 아래는 폴더마다 라벨 하나.
    밖이면 'ext.…'."""
    p = os.path.realpath(d)
    if p == WS or p.startswith(WS + '/'):
        rel = os.path.relpath(p, WS)
        labels = [WS_LABEL] + ([] if rel == '.' else rel.split('/'))
    else:
        labels = ['ext'] + [x for x in p.split('/') if x]
    return '.'.join([labels[0]] + [sanitize_label(x) for x in labels[1:]])


def path_for_cwd(cwd=None):
    """세션 path: cwd 에서 가장 가까운 상위(자기 포함) 중 claude-sessions 폴더(예전 마크다운 저장본)를 가진 곳.

    워크스페이스 최상위까지 올라가도 없으면 cwd 그대로 — 훅이 쓰는 「연 폴더 그대로」와 맞춘다(claude-sessions
    가 없는 새 환경에서 --path 없는 명령이 모두 WS_LABEL 로 가지 않게). 워크스페이스 밖이면 그 폴더 그대로('ext.…').
    """
    p = os.path.realpath(cwd or os.getcwd())
    if not (p == WS or p.startswith(WS + '/')):
        return dir_to_ltree(p)
    cur = p
    while True:
        if os.path.isdir(os.path.join(cur, 'claude-sessions')):
            return dir_to_ltree(cur)
        if cur == WS or cur == '/':
            return dir_to_ltree(p)
        cur = os.path.dirname(cur)


# ---------------------------------------------------------------- 범위 설정 (11절 3)

# 한 줄에 폴더 하나, # 뒤는 주석, 끝이 /** 면 그 폴더와 그 아래 전부. 훅(memdb_hook.py)은 기록 범위 · 주입 대상을
# 이 파일로 정한다. 파일 위치는 설정 MEMDB_ROOTS_FILE(기본 $MEMDB_HOME/conf/memdb_roots)
ROOTS_FILE = cfg.get('MEMDB_ROOTS_FILE')


def read_roots(fp=None):
    """conf/memdb_roots → [(줄 글, 폴더(절대 · 정규화), 아래 전부인가)]. 파일이 없거나 항목이 없으면 None
    (그때 훅은 아무 세션도 기록 · 주입하지 않는다)."""
    fp = fp or ROOTS_FILE
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    out = []
    for ln in lines:
        s = ln.split('#', 1)[0].strip()
        if not s:
            continue
        rec = s.endswith('/**')
        d = s[:-3] if rec else s
        d = os.path.normpath(os.path.abspath(cfg.expand(d or '/')))
        out.append((s, d, rec))
    return out or None


def root_ltree(d):
    """memdb_roots 한 줄의 폴더(정규화된 절대 경로) → ltree, 글자 그대로(링크를 풀지 않음). 링크를 푼 쪽은
    root_ltrees 가 함께 본다."""
    ws = os.path.normpath(cfg.get('MEMDB_WORKSPACE'))
    for base in dict.fromkeys((ws, WS)):        # 설정의 글자 그대로 · 링크를 푼 것
        if d == base or d.startswith(base + '/'):
            rel = os.path.relpath(d, base)
            return '.'.join([WS_LABEL] + [sanitize_label(x) for x in ([] if rel == '.' else rel.split('/'))])
    return '.'.join(['ext'] + [sanitize_label(x) for x in d.split('/') if x])


def root_ltrees(d):
    """한 줄의 폴더 → ltree 목록: 글자 그대로 + 심볼릭 링크를 푼 것(dir_to_ltree 와 같은 realpath, 다르면).
    세션 path 는 dir_to_ltree(realpath)로 정해지므로 줄이 링크 경로여도 맞게."""
    out = [root_ltree(d)]
    try:
        real = dir_to_ltree(d)
    except (OSError, ValueError):
        real = None
    if real and real not in out:
        out.append(real)
    return out


def _dir_forms(d):
    """폴더 → {정규화된 절대 경로, 링크를 푼 경로}."""
    a = os.path.normpath(os.path.abspath(os.path.expanduser(d)))
    out = {a}
    try:
        out.add(os.path.realpath(a))
    except (OSError, ValueError):
        pass
    return out


def roots_cover_dir(folder, roots):
    """연 폴더가 roots 의 한 줄에 덮이는가 — 폴더 · 줄 모두 글자 그대로와 링크를 푼 것을 함께 본다
    (예: ~/Workspace/team/x 가 /data/x 로 가는 링크여도 `~/Workspace/team/**` 에 덮임)."""
    if not folder or not roots:
        return False
    fs = _dir_forms(folder)
    for _s, d, rec in roots:
        for r in _dir_forms(d):
            r0 = r.rstrip('/') + '/'
            if any(f == r or (rec and f.startswith(r0)) for f in fs):
                return True
    return False


def roots_match(path, roots):
    """path(ltree)가 roots 의 한 줄에 덮이는가: 정확히 같거나, /** 줄이면 그 자손. 줄의 ltree 는 글자 그대로와
    링크를 푼 것 둘 다(root_ltrees). 연 폴더 자체가 링크인 경우는 roots_cover_dir 로 따로 본다(훅)."""
    if not path or not roots:
        return False
    for _s, d, rec in roots:
        for lt in root_ltrees(d):
            if path == lt or (rec and path.startswith(lt + '.')):
                return True
    return False


def roots_lines(conn, fp=None):
    """memdb roots: 파일 내용과 각 줄이 덮는 path 수(items) · 세션 수(sessions). 한 줄씩."""
    fp = fp or ROOTS_FILE
    roots = read_roots(fp)
    out = []
    if roots is None:
        out.append(f'{fp}: 없음(또는 항목 없음) — 훅은 아무 세션도 기록 · 주입하지 않음')
    else:
        out.append(f'{fp}: {len(roots)}줄')
        with conn.cursor() as c:
            for s, d, rec in roots:
                lts = root_ltrees(d)             # 글자 그대로 + 링크를 푼 것(다르면)
                cond = 'path <@ any(%s::ltree[])' if rec else 'path = any(%s::ltree[])'
                c.execute(f'select count(distinct path) from mem.items where {cond}', (lts,))
                n_path = c.fetchone()[0]
                c.execute(f'select count(*) from mem.sessions where {cond}', (lts,))
                n_sess = c.fetchone()[0]
                out.append(clip(f'  {s}  → {" · ".join(lts)}{" 아래 전부" if rec else ""} · path {n_path} · '
                                f'세션 {n_sess}', LINE_MAX))
        conn.rollback()
    out.append(f'주입: {"켬" if inject_on() else "끔(MEMDB_INJECT=0 — 기록만)"}')
    return out


def inject_on():
    """설정 MEMDB_INJECT 가 0 · off · no · false 가 아니면 주입한다."""
    return (cfg.get('MEMDB_INJECT') or '1').strip().lower() not in ('0', 'off', 'no', 'false')


_LTREE_RE = re.compile(r'^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$')


def resolve_path(arg=None, cwd=None):
    """--path 값: 없으면 cwd 로 결정, '/' · '.' · '~' 로 시작하면 폴더 그대로, 아니면 ltree 문자열."""
    if not arg:
        return path_for_cwd(cwd)
    if arg[0] in '/.~':
        return dir_to_ltree(os.path.expanduser(arg))
    if not _LTREE_RE.match(arg):
        raise MemdbError(f'path 형식 오류: {arg} (예: {WS_LABEL}.proj 또는 ~/Workspace/proj)')
    return arg


# ---------------------------------------------------------------- 연결

def conn_kwargs():
    """psycopg2.connect 에 넘길 덮어쓰기(MEMDB_PGHOST · MEMDB_DBNAME)."""
    kw = {}
    if PGHOST:
        kw['host'] = PGHOST
    if DBNAME_OVERRIDE:
        kw['dbname'] = DBNAME_OVERRIDE
    return kw


def full_dsn():
    """DSN + 덮어쓰기를 합친 libpq 접속 문자열(pg_dump · psql 에 넘긴다)."""
    return psycopg2.extensions.make_dsn(DSN or '', **conn_kwargs())


def dsn_label():
    """보여 줄 접속 설명(비밀번호는 뺀다): host · port · dbname · user."""
    try:
        d = psycopg2.extensions.parse_dsn(full_dsn())
    except psycopg2.ProgrammingError:
        return '(DSN 형식 오류)'
    keep = [f'{k}={d[k]}' for k in ('host', 'hostaddr', 'port', 'dbname', 'user') if d.get(k)]
    return ' '.join(keep) or '(libpq 기본값)'


def _raw_connect(connect_timeout, statement_timeout_ms):
    kw = dict(conn_kwargs(), connect_timeout=connect_timeout, application_name='memdb')
    if statement_timeout_ms:
        kw['options'] = f'-c statement_timeout={int(statement_timeout_ms)}'
    return psycopg2.connect(DSN or '', **kw)


def _first_line(e):
    s = str(e).strip().splitlines()
    return s[0] if s else type(e).__name__


def connect(autostart=True, start_timeout=40, connect_timeout=3, statement_timeout_ms=None):
    """DB 연결. 못 붙으면 기동 스크립트(설정 MEMDB_PG_START, 있을 때만)를 한 번 부르고 다시 시도.
    그래도 안 되면 MemdbError.

    훅은 autostart=False 로 부르고, 기동은 백그라운드로 따로 띄운다.
    """
    try:
        return _raw_connect(connect_timeout, statement_timeout_ms)
    except psycopg2.OperationalError as e:
        first = e
    if not autostart or not PG_START:
        raise MemdbError(f'DB 접속 실패: {_first_line(first)}')
    try:
        subprocess.run(['bash', PG_START], timeout=start_timeout,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MemdbError(f'DB 접속 실패, 기동 스크립트가 {start_timeout}s 안에 끝나지 않음')
    except OSError as e:
        raise MemdbError(f'DB 접속 실패, 기동 스크립트 실행 불가: {_first_line(e)}')
    try:
        return _raw_connect(connect_timeout, statement_timeout_ms)
    except psycopg2.OperationalError as e:
        raise MemdbError(f'DB 접속 실패(기동 스크립트 뒤에도): {_first_line(e)}')


# ---------------------------------------------------------------- 공통

def one_line(s):
    return re.sub(r'\s+', ' ', (s or '')).strip()


def clip(s, n):
    s = s or ''
    if n <= 0:
        return ''
    return s if len(s) <= n else s[:max(n - 1, 0)] + '…'


# ---------------------------------------------------------------- 비밀값 가림 (12절 1)

# <private>…</private> 구간은 통째로(닫힘이 없으면 그 글 끝까지). 대소문자 · 태그 안 공백 무시.
# 단 `<private>` 처럼 백틱으로 감싼 것은 태그를 말하는 글이라 시작으로 보지 않는다(그 뒤 글 전체가 지워지지 않게)
_PRIVATE_RE = re.compile(r'(?<!`)<\s*private\s*>(?!`).*?(?:<\s*/\s*private\s*>|\Z)', re.S | re.I)
# 13절 덧붙임(0.8.0, 12-17 wrap 결함): 네 블록 글(wrap · PostCompact)에서는 닫힘 없는 <private> 이 다음 제목 줄(## …
# 또는 **…** 한 줄) 앞까지만 간다 — 예전에는 글 끝까지 지워 뒤 블록(## 끝난 일)이 통째로 사라져 「블록 빠짐」이 됐다.
# 닫힌 <private>…</private> 쌍은 먼저(제목을 넘어도) 통째로 가린다
_PRIVATE_PAIR_RE = re.compile(r'(?<!`)<\s*private\s*>(?!`).*?<\s*/\s*private\s*>', re.S | re.I)
_PRIVATE_OPEN_BLOCK_RE = re.compile(
    r'(?<!`)<\s*private\s*>(?!`).*?(?=\n[ \t]{0,3}(?:#{1,6}[ \t]|\*\*[^*\n]+\*\*[ \t]*[:：]?[ \t]*(?:\n|\Z))|\Z)',
    re.S | re.I)
PRIVATE_MARK = '[private 생략]'
# 정형 비밀값 — (종류, 식, 남길 앞 그룹 수). 앞 그룹(열쇠 이름 · 머리)은 남기고 값만 [가림:종류] 로 바꾼다.
# 오탐보다 놓침이 더 나쁘다(12절 1) — 단 일감 번호 · 해시 · uuid · 버전 문자열은 걸리지 않게 앞머리가
# 정해진 꼴만 본다. 값 자리에 이미 「[가림:」 · 「[private」 가 있으면 다시 가리지 않는다(멱등).
_ALNUM_IN = r'(?=[^\s"\'`,;&<>]*[A-Za-z0-9가-힣])'
_SECRET_PATTERNS = [
    ('pem', re.compile(r'-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|KEY)[A-Z0-9 ]*-----.*?'
                       r'(?:-----END [A-Z0-9 ]*-----|\Z)', re.S)),
    ('anthropic', re.compile(r'(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{8,}')),
    ('openai', re.compile(r'(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}')),
    ('github', re.compile(r'(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})')),
    ('slack', re.compile(r'(?<![A-Za-z0-9_-])xox[bpasr]-[A-Za-z0-9-]{10,}')),
    ('aws', re.compile(r'(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])')),
    ('google', re.compile(r'(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}')),
    ('jwt', re.compile(r'(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{6,}'
                       r'|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}')),
]
# (종류, 식) — 그룹 1 은 남기고 그룹 2(값)만 가린다
_SECRET_KV_PATTERNS = [
    ('bearer', re.compile(r'(?i)(\bauthorization["\']?\s*[:=]\s*["\']?(?:(?:bearer|basic|token|digest)\s+)?)'
                          r'(?!\[가림|\[private|(?:bearer|basic|token|digest)\b)' + _ALNUM_IN + r'([^\s"\'`,;]+)')),
    ('bearer', re.compile(r'(?i)(\bbearer\s+)(?!\[가림|\[private)([A-Za-z0-9._~+/=-]{12,})')),
    ('url', re.compile(r'(?i)(\b[a-z][a-z0-9+.-]*://[^\s:/@"\'`<>]+:)(?!\[가림|\[private)([^\s@/"\'`<>]+)(?=@)')),
    ('password', re.compile(
        r'(?i)((?:password|passwd|pass_?phrase|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|'
        r'client[_-]?secret|비밀\s*번호|패스워드|암호)["\']?\s*[:=]\s*["\']?)'
        r'(?!\[가림|\[private)' + _ALNUM_IN + r'([^\s"\'`,;&<>]+)')),
]


def redact(text, blocks=False):
    """비밀값 가림(12절 1). 반환 (가린 글, {종류: 개수}). None · 빈 글은 그대로.

    `<private>…</private>`(닫힘 없으면 끝까지) → `[private 생략]`, 정형 비밀값(PEM · sk-/sk-ant- · ghp_/github_pat_ ·
    xox?- · AKIA · AIza · JWT · Authorization/Bearer 값 · URL 의 user:pass@ 의 pass · password=/passwd:/pwd=/secret=/
    token=/api_key=/비밀번호:/패스워드=/암호: 뒤 값 · libpq DSN password=) → `[가림:종류]`. 다시 돌려도 같다(멱등).
    blocks(네 블록 글 — apply_blocks): 닫힘 없는 `<private>` 은 다음 제목 줄 앞까지만(뒤 블록을 지우지 않게).
    """
    if not text or not isinstance(text, str):
        return text, {}
    hits = {}

    def count(kind, n):
        if n:
            hits[kind] = hits.get(kind, 0) + n
    if blocks:
        text, n = _PRIVATE_PAIR_RE.subn(PRIVATE_MARK, text)
        count('private', n)
        text, n = _PRIVATE_OPEN_BLOCK_RE.subn(PRIVATE_MARK, text)
    else:
        text, n = _PRIVATE_RE.subn(PRIVATE_MARK, text)
    count('private', n)
    for kind, rx in _SECRET_PATTERNS:
        text, n = rx.subn(f'[가림:{kind}]', text)
        count(kind, n)
    for kind, rx in _SECRET_KV_PATTERNS:
        text, n = rx.subn(lambda m, k=kind: m.group(1) + f'[가림:{k}]', text)
        count(kind, n)
    return text, hits


def redacted(text):
    """redact 의 글만."""
    return redact(text)[0]


# 가릴 것이 있을 수 있는 행을 DB 에서 먼저 고르는 식(redact-scan) — redact 가 보는 꼴의 앞머리를 넉넉히 잡는다
REDACT_SQL_RE = (r'private|-----BEGIN|sk-|gh[pousr]_|github_pat_|xox[bpasr]-|AKIA|ASIA|AIza|eyJ|bearer|authorization|'
                 r'://[^[:space:]/@:]+:[^[:space:]@/]+@|password|passwd|pass_?phrase|pwd|secret|token|api[_-]?key|'
                 r'apikey|access[_-]?key|private[_-]?key|비밀[[:space:]]*번호|패스워드|암호')


ISSUE_MAX = 40


def norm_issue(issue):
    """'#10001' 은 그대로, 숫자 4–7자리가 든 글은 '#숫자', 그 밖(#\\d+ 꼴이 아닌 것)은 한 줄 40자로 자른다."""
    if not issue:
        return None
    s = one_line(str(issue))
    if not s:
        return None
    if re.fullmatch(r'#\d+', s):
        return s
    m = re.search(r'\d{4,7}', s)
    return '#' + m.group(0) if m else clip(s, ISSUE_MAX)


def parse_id(s):
    """'123' · '#123' · 'note#123' · 'task#123' → 123"""
    m = re.fullmatch(r'\s*(?:[a-z]+)?#?(\d+)\s*', str(s))
    if not m:
        raise MemdbError(f'번호 형식 오류: {s}')
    return int(m.group(1))


def _date(v):
    if v is None or v == '':
        return None
    if isinstance(v, _dt.date):
        return v
    try:
        return _dt.date.fromisoformat(str(v))
    except ValueError:
        raise MemdbError(f'날짜 형식 오류: {v} (YYYY-MM-DD)')


def _mmdd(d):
    return d.strftime('%m-%d') if d else '-----'


TOPIC_TAG_MIN_TITLE = 30   # 토픽 꼬리를 붙여도 제목이 이만큼은 남아야 붙인다


# 결정 줄의 「— 이유: …」 부터 끝까지(9절 4: 한 줄 한도를 지킬 때 중간을 「…」로 자르지 않고 이유 앞까지만 남긴다)
_REASON_TAIL_RE = re.compile(r'\s*(?:[—–]|\s-)\s*이유\s*[:：].*$')


def fmt_item_line(row, width=LINE_MAX, topics=None, cut_reason=False):
    """#123 12-16 decision/active ws.proj  제목… [#10001] {arch,ops}  (≤ width 자)

    토픽 꼬리는 자리가 있을 때만(제목이 TOPIC_TAG_MIN_TITLE 자 아래로 잘려야 하면 생략).
    cut_reason: 제목이 자리를 넘으면 먼저 「— 이유: …」 앞까지만 남긴다(그래도 넘으면 그때 「…」로 자름).
    """
    iid, on, kind, status, path, title, issue = row[:7]
    head = f'#{iid} {_mmdd(on)} {kind}/{status} {clip(str(path), 50)}  '
    t = one_line(title)
    tag = (' {' + ','.join(topics) + '}') if topics else ''

    def room_for(s):
        return width - len(head) - (len(f' [{issue}]') if issue and issue not in s else 0)
    if cut_reason and len(t) + len(tag) > room_for(t):
        t2 = _REASON_TAIL_RE.sub('', t).rstrip(' —–-')
        if t2:
            t = t2
    tail = f' [{issue}]' if issue and issue not in t else ''
    room = width - len(head) - len(tail)
    if tag and len(t) + len(tag) > room and room - len(tag) < min(len(t), TOPIC_TAG_MIN_TITLE):
        tag = ''
    return head + clip(t, room - len(tag)) + tail + tag


def meta_set(conn, key, value):
    with conn.cursor() as c:
        c.execute("""insert into mem.meta(key, value, updated_at) values (%s, %s, now())
                     on conflict (key) do update set value = excluded.value, updated_at = now()""",
                  (key, value))
    conn.commit()


def meta_get(conn, key):
    with conn.cursor() as c:
        c.execute('select value, updated_at from mem.meta where key = %s', (key,))
        return c.fetchone()


# ---------------------------------------------------------------- items

def item_hash(*parts):
    return hashlib.sha1('\x1f'.join('' if p is None else str(p) for p in parts).encode()).hexdigest()


def add_item(conn, path, kind, title, body=None, issue=None, status=None, happened_on=None,
             session_id=None, source=None, hash_=None, supersede_context=True, commit=True, topics=None):
    """항목 하나 넣기. 반환 (id, 새로 넣었나).

    - status 기본: todo → open, 나머지 → active
    - happened_on 기본: 오늘
    - hash 기본: path·kind·title·body·날짜·issue. 같은 것이 있으면 넣지 않고 그 id 를 돌려준다
    - topics: 이미 정식 이름으로 푼 목록(resolve_topics). 해시에는 넣지 않는다 — 같은 항목이 이미 있으면
      그 행의 topics 에 없는 것만 더한다(updated_at 은 건드리지 않음)
    - kind=context 를 새로 넣으면 같은 path 의 이전 active context 는 superseded(supersede_context=False 로 끔)
    - kind=context 가 해시 충돌(같은 날 같은 글)이고 그 옛 행이 superseded 면 옛 행을 다시 active 로,
      지금 active context 는 superseded(X→Y→X 에서 마지막 X 가 active). 이때 created 는 False
    - 제목 · 본문은 비밀값을 가린 뒤 넣는다(12절 1 — redact). 해시도 가린 글로
    """
    topics = list(dict.fromkeys(topics or []))
    title, body = redacted(title), redacted(body)
    if kind not in KINDS:
        raise MemdbError(f'kind 오류: {kind} ({" · ".join(KINDS)})')
    status = status or ('open' if kind == 'todo' else 'active')
    if status not in STATUSES:
        raise MemdbError(f'status 오류: {status} ({" · ".join(STATUSES)})')
    title = clip(one_line(title), 200)
    if not title:
        raise MemdbError('title 이 비었음')
    body = body.replace('\x00', '') if body else body
    issue = norm_issue(issue)
    on = _date(happened_on) if happened_on is not None else _dt.date.today()
    h = hash_ or item_hash(path, kind, title, body, on, issue)
    with conn.cursor() as c:
        c.execute("""insert into mem.items(path, kind, status, title, body, issue, happened_on,
                                           session_id, source, hash, topics)
                     values (%s::ltree, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[])
                     on conflict (hash) do nothing returning id""",
                  (path, kind, status, title, body, issue, on, session_id, source, h, topics))
        r = c.fetchone()
        if not r and topics:
            c.execute("""update mem.items
                            set topics = array(select x from unnest(topics) x
                                               union select y from unnest(%s::text[]) y order by 1)
                          where hash = %s and not (topics @> %s::text[])""", (topics, h, topics))
        if r:
            iid, created = r[0], True
            if kind == 'context' and supersede_context:
                c.execute("""update mem.items set status = 'superseded', superseded_by = %s, updated_at = now()
                             where path = %s::ltree and kind = 'context' and status = 'active' and id <> %s""",
                          (iid, path, iid))
        else:
            c.execute('select id, kind, status, path::text from mem.items where hash = %s', (h,))
            iid, okind, ostatus, opath = c.fetchone()
            created = False
            if (kind == 'context' and supersede_context and okind == 'context'
                    and ostatus == 'superseded' and opath == path):
                c.execute("""update mem.items set status = 'active', superseded_by = null, updated_at = now()
                             where id = %s""", (iid,))
                c.execute("""update mem.items set status = 'superseded', superseded_by = %s, updated_at = now()
                             where path = %s::ltree and kind = 'context' and status = 'active' and id <> %s""",
                          (iid, path, iid))
    if commit:
        conn.commit()
    return iid, created


def _like(w):
    return '%' + w.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def _find_where(words, path, kind=None, since=None, until=None, all_paths=False, history=False,
                include_raw=False, topics=None, any_word=False):
    """find 의 where 절. kind 를 주면 그대로(raw 포함 가능), 안 주면 include_raw 가 아닐 때 raw 를 뺀다.

    topics: 정식 이름 목록(resolve_topics 로 푼 것) — 그중 하나라도 가진 항목만.
    any_word: 낱말 OR(하나라도 맞으면). 기본은 AND.
    """
    where, params = [], []
    if topics:
        where.append('i.topics && %s::text[]')
        params.append(list(topics))
    if words:
        where.append('(' + (' or ' if any_word else ' and ').join(
            '(i.title ilike %s or i.body ilike %s)' for _ in words) + ')')
        for w in words:
            params += [_like(w), _like(w)]
    if not all_paths:
        where.append('(i.path @> %s::ltree or i.path <@ %s::ltree)')
        params += [path, path]
    if kind:
        ks = [k.strip() for k in kind.split(',') if k.strip()]
        for k in ks:
            if k not in KINDS:
                raise MemdbError(f'kind 오류: {k}')
        where.append('i.kind = any(%s)')
        params.append(ks)
    elif not include_raw:
        where.append("i.kind <> 'raw'")
    if since:
        where.append('i.happened_on >= %s')
        params.append(_date(since))
    if until:
        where.append('i.happened_on <= %s')
        params.append(_date(until))
    if not history:
        where.append("i.status in ('active','open')")
    else:
        where.append("i.status <> 'unconfirmed'")     # 12절 2: 미확인 뜻 후보는 찾기 기본에서 뺀다
    return where, params


def find_items(conn, words, path, kind=None, since=None, until=None, all_paths=False,
               history=False, limit=5, include_raw=False, topics=None, any_word=False):
    """낱말 AND(any_word 면 OR) · 각 낱말 부분 일치(ILIKE). 반환 (행 목록, 더 있나). 행 [7] 은 topics.

    순위(9절 2 ②): 제목에 맞은 낱말 수 > 제목 · 본문에 맞은 낱말 수 > 최신(happened_on, id).
    기본은 kind raw 를 뺀다. include_raw=True 또는 kind 에 raw 를 주면 들어간다.
    topics 를 주면(정식 이름) 그중 하나라도 가진 항목만.
    """
    where, params = _find_where(words, path, kind, since, until, all_paths, history, include_raw, topics, any_word)
    sel, sp = '', []
    if words:
        sel = (', ' + ' + '.join('(i.title ilike %s)::int' for _ in words) + ' as t_hit, '
               + ' + '.join('(i.title ilike %s or i.body ilike %s)::int' for _ in words) + ' as a_hit')
        sp = [_like(w) for w in words] + [x for w in words for x in (_like(w), _like(w))]
    sql = ('select i.id, i.happened_on, i.kind, i.status, i.path, i.title, i.issue, i.topics' + sel
           + ' from mem.items i' + (' where ' + ' and '.join(where) if where else '')
           + ' order by ' + ('t_hit desc, a_hit desc, ' if words else '')
           + 'i.happened_on desc nulls last, i.id desc limit %s')
    with conn.cursor() as c:
        c.execute(sql, sp + params + [limit + 1])
        rows = [r[:8] for r in c.fetchall()]
    conn.rollback()
    return rows[:limit], len(rows) > limit


def count_raw_matches(conn, words, path, since=None, until=None, all_paths=False, history=False, topics=None,
                      any_word=False):
    """같은 조건으로 kind raw 에서만 맞는 건수(find 기본 결과 끝의 「raw 에 N건 더」용)."""
    where, params = _find_where(words, path, 'raw', since, until, all_paths, history, topics=topics,
                                any_word=any_word)
    with conn.cursor() as c:
        c.execute('select count(*) from mem.items i where ' + ' and '.join(where), params)
        n = c.fetchone()[0]
    conn.rollback()
    return n


def kind_counts(conn, words, path, kind=None, since=None, until=None, all_paths=False, history=False,
                include_raw=False, topics=None, any_word=False):
    """같은 조건으로 맞은 항목의 kind 별 건수 [(kind, n)] — 많은 것부터(9절 2 ④)."""
    where, params = _find_where(words, path, kind, since, until, all_paths, history, include_raw, topics, any_word)
    with conn.cursor() as c:
        c.execute('select i.kind, count(*) from mem.items i' + (' where ' + ' and '.join(where) if where else '')
                  + ' group by 1 order by 2 desc, 1', params)
        rows = c.fetchall()
    conn.rollback()
    return rows


def query_terms(conn, text):
    """10절 1: DB 함수 mem.query_terms 로 낱말 나누기 → [{'ord','term','canon','alts','issue'}]. rollback 하지 않는다."""
    with conn.cursor() as c:
        c.execute('select ord, term, canon, alts, issue from mem.query_terms(%s) order by ord', (text or '',))
        return [dict(zip(('ord', 'term', 'canon', 'alts', 'issue'), r)) for r in c.fetchall()]


# mem.search 반환 칸 순서
SEARCH_COLS = ('id', 'happened_on', 'kind', 'status', 'path', 'topics', 'title', 'issue', 'stage', 'score', 'hits',
               'topic_hits', 'total', 'kinds')


def db_search(conn, path, query, kinds=None, topics=None, since=None, until=None, limit=5, history=False,
              scope='near', stages=None, unconfirmed=False):
    """DB 함수 mem.search 를 그대로 부른다 → dict 목록(SEARCH_COLS). rollback 하지 않는다.
    unconfirmed(12절 2): 미확인 뜻 후보도 넣는다(기본은 어느 단계에서도 뺀다 — find --all 만)."""
    with conn.cursor() as c:
        c.execute("""select id, happened_on, kind, status, path::text, topics, title, issue, stage, score, hits,
                            topic_hits, total, kinds
                       from mem.search(%s::ltree, %s, %s::text[], %s::text[], %s::date, %s, %s::date, %s, %s,
                                       %s::int[], %s)""",
                  (path, query or '', list(kinds) if kinds else None, list(topics) if topics else None,
                   _date(since), int(limit), _date(until), bool(history), scope, list(stages) if stages else None,
                   bool(unconfirmed)))
        return [dict(zip(SEARCH_COLS, r)) for r in c.fetchall()]


def _row8(d):
    """fmt_item_line 이 받는 꼴 (id, happened_on, kind, status, path, title, issue, topics)."""
    return (d['id'], d['happened_on'], d['kind'], d['status'], d['path'], d['title'], d['issue'], d['topics'] or [])


def search(conn, words, path, kind=None, since=None, until=None, all_paths=False, history=False, limit=5,
           include_raw=False, topics=None, fallback=True, unconfirmed=False):
    """find 본체 — 10절 1 부터 DB 함수 mem.search 를 쓴다(낱말 나누기 · 같은 말 · 단계 · 순위가 훅 · ask 와 같음).

    단계: AND → 0건이면 OR(낱말 둘 이상) → 그래도 0건이면 지난 기록(done · superseded · invalid) 포함 OR.
    find 는 kind 를 늘 넘긴다(기본 = raw 뺀 전부, --raw = 전부, --kind = 그것) — 그래서 단계 3 에서도 raw 는 --raw ·
    --kind raw 일 때만 들어온다(7절 7 그대로). 낱말이 없으면 조건만으로 최신순 목록.

    반환 dict: rows(8칸 행) · more · any_word(OR 로 찾았나) · past(지난 기록으로 넓혔나) · kinds[(kind, n)] ·
              raw_n(기본 결과에서 raw 를 뺐을 때 raw 에서도 같은 단계로 맞는 건수, 아니면 0) · stage · terms
    """
    query = ' '.join(w for w in (words or []) if w.strip())
    if kind:
        ks = [k.strip() for k in kind.split(',') if k.strip()]
        for k in ks:
            if k not in KINDS:
                raise MemdbError(f'kind 오류: {k}')
    elif include_raw:
        ks = list(KINDS)
    else:
        ks = [k for k in KINDS if k != 'raw']
    scope = 'all' if all_paths else 'near'
    terms = query_terms(conn, query) if query else []
    if query and not terms:
        conn.rollback()
        return {'rows': [], 'more': False, 'any_word': False, 'past': False, 'kinds': [], 'raw_n': 0, 'stage': 0,
                'terms': [], 'dropped': True}
    res = db_search(conn, path, query, kinds=ks, topics=topics, since=since, until=until, limit=limit,
                    history=history, scope=scope, stages=None if fallback else [1], unconfirmed=unconfirmed)
    stage = res[0]['stage'] if res else 0
    n = len(terms[:12])
    top = res[0] if res else None
    any_word = bool(res) and n > 1 and (stage == 2 or
                                        (stage == 3 and (top['hits'] or 0) + (top['topic_hits'] or 0) < n))
    out = {'rows': [_row8(d) for d in res], 'more': bool(res) and res[0]['total'] > limit, 'any_word': any_word,
           'past': stage == 3 and not history, 'stage': stage, 'terms': terms,
           'kinds': sorted((top['kinds'] or {}).items(), key=lambda kv: (-kv[1], kv[0])) if top else [],
           'raw_n': 0}
    if not kind and not include_raw:
        # 같은 단계(못 찾았으면 마지막으로 본 단계)로 raw 만 센다. find 는 kind 를 늘 넘기므로 history 면 단계 3 을
        # 건너뛴다(mem.search) — 그때 마지막은 2(낱말 둘 이상) 또는 1
        if stage:
            st = stage
        elif not query or not fallback:
            st = 1
        elif history:
            st = 2 if n > 1 else 1
        else:
            st = 3
        rr = db_search(conn, path, query, kinds=['raw'], topics=topics, since=since, until=until, limit=1,
                       history=history, scope=scope, stages=[st], unconfirmed=unconfirmed)
        out['raw_n'] = rr[0]['total'] if rr else 0
    conn.rollback()
    return out


# ---------------------------------------------------------------- ask (10절 2)

ASK_MAX = 2000
ASK_BODY = 1200
ASK_CLEAR = 10            # 1위 점수가 2위보다 이만큼(낱말 하나 몫) 넘게 높으면 본문 1건, 아니면 2건
_REASON_LINE_RE = re.compile(r'이유\s*[:：]|경과\s*[:：]|처음\s.+(?:→|->)\s*바뀜|근거\s*[:：]')


def _body_for(kind, title, body, room):
    """본문 room 자 안. 결정이면 이유 · 경과 줄을 먼저(제목에 「이유:」 가 있으면 제목도 본문 앞에)."""
    body = (body or '').strip()
    lines = [ln for ln in body.split('\n') if ln.strip()]
    if kind == 'decision':
        first = [ln for ln in lines if _REASON_LINE_RE.search(ln)]
        rest = [ln for ln in lines if not _REASON_LINE_RE.search(ln)]
        lines = first + rest
        if _REASON_LINE_RE.search(title or ''):
            lines = ['제목: ' + one_line(title)] + lines
    if not lines:
        lines = ['(본문 없음) 제목: ' + one_line(title)]
    text = '\n'.join(lines)
    return clip(text, room)


def ask_text(conn, question, path, max_chars=ASK_MAX, body_chars=ASK_BODY, limit=5):
    """`memdb ask`: search 상위 limit 한 줄 목록 + 1위(뚜렷하면 1건, 아니면 2건) 본문(body_chars 안, 결정은 이유 ·
    경과 줄 먼저). 단계가 2–3 이면 첫 줄에 표시. 전체 ≤ max_chars. 못 찾으면 한 줄."""
    terms = query_terms(conn, question)
    words = ' · '.join(t['term'] for t in terms[:12])
    if not terms:
        conn.rollback()
        return '(찾을 낱말 없음 — 불용어 · 한 글자만 있음)'
    res = db_search(conn, path, question, limit=limit)
    if not res:
        conn.rollback()
        return clip(f'(관련 기록 없음 — 낱말: {words} · 범위 {path} 조상+자손)', max_chars)
    stage = res[0]['stage']
    out = []
    if stage == 2:
        out.append(clip(f'(단계 2: AND 0건 → OR · 낱말 {words})', LINE_MAX))
    elif stage == 3:
        out.append(clip(f'(단계 3: 지난 기록 · 원문까지 · 낱말 {words})', LINE_MAX))
    out += [fmt_item_line(_row8(d), topics=d['topics']) for d in res]
    if res[0]['total'] > len(res):
        out.append(f'… 맞은 것 {res[0]["total"]}건 중 {len(res)} (더: memdb find 낱말 -n 20)')
    pick = res[:1] if len(res) == 1 or (res[0]['score'] or 0) - (res[1]['score'] or 0) >= ASK_CLEAR else res[:2]
    with conn.cursor() as c:
        c.execute('select id, kind, title, body from mem.items where id = any(%s)', ([d['id'] for d in pick],))
        bodies = {r[0]: r[1:] for r in c.fetchall()}
    conn.rollback()
    head = '\n'.join(out)
    budget = min(body_chars, max_chars - len(head) - 1)
    for i, d in enumerate(pick):
        if d['id'] not in bodies:
            continue
        kind, title, body = bodies[d['id']]
        mark = f'--- #{d["id"]} 본문 (전체: memdb show {d["id"]})'
        room = (budget // (len(pick) - i)) - len(mark) - 2
        if room < 40:
            break
        b = _body_for(kind, title, body, room)
        part = mark + '\n' + b
        out.append(part)
        budget -= len(part) + 1
    text = '\n'.join(out)
    return text if len(text) <= max_chars else text[:max_chars - 1] + '…'


# ---------------------------------------------------------------- 입력 훅 선주입 (10절 3)

RELATED_MAX = 600
RELATED_N = 4
RELATED_HEAD = '[memdb 관련 — 미리 찾음, 필요하면 memdb show ID]'
_PAST_RE = re.compile(r'지난번|저번|예전|그때|왜\s*그렇게|언제|어떻게\s*됐|했었|결정했|정했')
_ISSUE_TRIGGER_RE = re.compile(r'(?<![\w&#])#\d{4,6}(?!\d)')


def related_trigger(conn, path, prompt):
    """선주입 트리거: 일감 번호(#4–6자리) · 과거를 묻는 말 · 토픽 이름/별칭(낱말 단위) 중 무엇이 걸렸나('' 면 없음).
    rollback 하지 않는다."""
    if _ISSUE_TRIGGER_RE.search(prompt):
        return '일감'
    if _PAST_RE.search(prompt):
        return '과거'
    lk = _topic_lookup(topic_rows(conn, path))
    if lk:
        for t in query_terms(conn, prompt):
            for a in t['alts'] or []:
                if _topic_key(a) in lk:
                    return '토픽 ' + lk[_topic_key(a)]
    return ''


def related_text(conn, path, prompt, exclude=(), max_chars=RELATED_MAX, n=RELATED_N):
    """search(path 와 자손, 입력) 상위 n 건(이미 넣은 id 는 빼고, 낱말이 하나도 안 맞은 것도 뺀다)을 머리와 함께
    한 줄씩 ≤ max_chars. 반환 (글, [id]). 없으면 ('', []). rollback 하지 않는다."""
    res = db_search(conn, path, prompt, limit=n + 8, scope='down')
    ex = set(exclude or ())
    pick = [d for d in res if (d['hits'] or 0) >= 1 and d['id'] not in ex][:n]
    if not pick:
        return '', []
    width = min(LINE_MAX, max(60, (max_chars - len(RELATED_HEAD) - 1) // len(pick) - 1))
    lines = [RELATED_HEAD]
    ids = []
    for d in pick:
        ln = fmt_item_line(_row8(d), width=width)
        if len('\n'.join(lines + [ln])) > max_chars:
            break
        lines.append(ln)
        ids.append(d['id'])
    if not ids:
        return '', []
    return '\n'.join(lines), ids


# ---------------------------------------------------------------- 같은 말 (10절 5)

def synonym_add(conn, term, canon):
    """같은 말 하나(term → canon). canon 이 이미 다른 묶음의 낱말이면 그 묶음의 canon 으로. 멱등.
    반환 ('new' | 'same' | 'changed', term, canon)."""
    term = one_line(term).lower()
    canon = one_line(canon).lower()
    if not term or not canon or ' ' in term or ' ' in canon:
        raise MemdbError('낱말 · canon 은 빈칸 없는 한 낱말')
    with conn.cursor() as c:
        c.execute('select canon from mem.synonyms where term = %s', (canon,))
        r = c.fetchone()
        canon = r[0] if r else canon
        c.execute('insert into mem.synonyms(term, canon) values (%s, %s) on conflict (term) do nothing', (canon, canon))
        c.execute('select canon from mem.synonyms where term = %s', (term,))
        r = c.fetchone()
        if r and r[0] == canon:
            st = 'same'
        elif r:
            c.execute('update mem.synonyms set canon = %s where term = %s', (canon, term))
            st = 'changed'
        else:
            c.execute('insert into mem.synonyms(term, canon) values (%s, %s)', (term, canon))
            st = 'new'
    conn.commit()
    return st, term, canon


def synonym_lines(conn, term=None):
    """같은 말 묶음 한 줄씩(canon: 낱말들). term 을 주면 그 낱말의 묶음만."""
    with conn.cursor() as c:
        if term:
            c.execute("""select canon, array_agg(term order by term) from mem.synonyms
                          where canon = coalesce((select canon from mem.synonyms where term = lower(%s)), lower(%s))
                          group by canon""", (term, term))
        else:
            c.execute('select canon, array_agg(term order by term) from mem.synonyms group by canon order by canon')
        rows = c.fetchall()
    conn.rollback()
    return [clip(f'{cn}: ' + ' · '.join(ts), LINE_MAX) for cn, ts in rows]


def show_text(conn, iid, max_chars=2000):
    with conn.cursor() as c:
        c.execute("""select id, happened_on, kind, status, path, title, issue, body, source, session_id,
                            created_at, superseded_by, topics from mem.items where id = %s""", (iid,))
        r = c.fetchone()
    conn.rollback()
    if not r:
        raise MemdbError(f'#{iid} 없음')
    body = r[7] or ''
    out = [fmt_item_line(r, topics=r[12]), 'title: ' + r[5]]
    meta = [f'만든 때 {r[10]:%Y-%m-%d %H:%M}']
    if r[12]:
        meta.append('토픽 ' + ','.join(r[12]))
    if r[8]:
        meta.append(f'출처 {r[8]}')
    if r[9]:
        meta.append(f'세션 {r[9]}')
    if r[11]:
        meta.append(f'바뀜 → #{r[11]}')
    out.append(' · '.join(meta))
    out.append('---')
    if len(body) > max_chars:
        out.append(body[:max_chars])
        out.append(f'… (잘림: 전체 {len(body)}자 중 {max_chars}자, --max 로 늘림)')
    else:
        out.append(body)
    return '\n'.join(out)


def set_item_status(conn, iid, status, result=None, superseded_by=None):
    if status not in STATUSES:
        raise MemdbError(f'status 오류: {status}')
    with conn.cursor() as c:
        if superseded_by is not None:
            c.execute('select 1 from mem.items where id = %s', (superseded_by,))
            if not c.fetchone():
                raise MemdbError(f'#{superseded_by} 없음')
        tail = f'결과({_dt.date.today():%m-%d}): {redacted(result)}' if result else None
        c.execute("""update mem.items set status = %s, updated_at = now(),
                            superseded_by = coalesce(%s, superseded_by),
                            body = case when %s::text is null then body
                                        when coalesce(body, '') = '' then %s
                                        else body || E'\\n\\n' || %s end
                     where id = %s returning id""",
                  (status, superseded_by, tail, tail, tail, iid))
        if not c.fetchone():
            conn.rollback()
            raise MemdbError(f'#{iid} 없음')
    conn.commit()


def supersede_item(conn, old, new):
    """OLD → superseded(superseded_by NEW). NEW 가 decision 이면 NEW 본문 끝에 경과 한 줄(9절 3, 멱등):
    「경과: #OLD 제목 (YYYY-MM-DD) → 바뀜」. 같은 OLD 의 경과 줄이 이미 있으면 붙이지 않는다.
    반환: 경과 줄을 새로 붙였나."""
    if old == new:
        raise MemdbError('OLD 와 NEW 가 같음')
    with conn.cursor() as c:
        c.execute('select kind, body from mem.items where id = %s for update', (new,))
        rn = c.fetchone()
        if not rn:
            raise MemdbError(f'#{new} 없음')
        c.execute('select title, happened_on from mem.items where id = %s', (old,))
        ro = c.fetchone()
        if not ro:
            conn.rollback()
            raise MemdbError(f'#{old} 없음')
        added = False
        if rn[0] == 'decision':
            body = rn[1] or ''
            if not re.search(rf'(?m)^경과: #{old}(?!\d)', body):
                on = ro[1].isoformat() if ro[1] else '날짜 없음'
                line = f'경과: #{old} {clip(one_line(ro[0]), 100)} ({on}) → 바뀜'
                c.execute("""update mem.items set body = case when coalesce(body, '') = '' then %s
                                                         else body || E'\\n' || %s end,
                                                  updated_at = now() where id = %s""", (line, line, new))
                added = True
    set_item_status(conn, old, 'superseded', superseded_by=new)   # commit 은 여기서(경과 줄과 함께)
    return added


# ---------------------------------------------------------------- state

STATE_FOOTER = '더 찾기: memdb find 낱말 · 본문: memdb show ID · 마무리: memdb wrap'


def state_footer(path):
    """state 꼬리 한 줄. wrap 은 --path 없으면 Bash 의 현재 폴더로 path 를 정하므로(cd 하면 다른 path 에 들어감)
    이 글의 path 를 --path 로 박아 둔다."""
    return f'{STATE_FOOTER} --path {path}'


TODO_SHOW = 20            # 열린 할 일 줄 수 상한(묶음 전체)
TRACK_SHOW = 4            # 8절 6: 묶음마다 최근 몇 건
TRACK_ACTIVE_DAYS = 30    # 8절 6: 이 날수 안에 활동이 있는 트랙만 묶음으로

# 트랙 활동 시각: 항목 생성 · 갱신. 단 md 에서 가져온 항목(출처 '….md:줄')은 가져온 때가 아니라 그 일이 있은 날
# (happened_on), 가져온 뒤 상태가 바뀐 것(updated_at 이 created_at 보다 1분 넘게 뒤)은 그 갱신 시각.
_ACTIVITY_SQL = r"""greatest(case when source ~ '\.md:[0-9]+$' then happened_on::timestamptz else created_at end,
                             case when updated_at > created_at + interval '1 minute' then updated_at end)"""


# 생긴 시각: md 에서 가져온 항목은 그 일이 있은 날, 아니면 만든 때. 「하위 경로 최근」은 갱신(상태 일괄 정리 등)은
# 세지 않는다 — 옛 할 일 수백 건을 한꺼번에 고친 날 그것들이 「최근」으로 올라오지 않게
_BORN_SQL = r"""(case when source ~ '\.md:[0-9]+$' then happened_on::timestamptz else created_at end)"""


def track_activity(conn, path):
    """그 path(정확히)의 트랙별 (마지막 활동 시각, 최근 TRACK_ACTIVE_DAYS 일 안인가). rollback 하지 않는다."""
    with conn.cursor() as c:
        c.execute(f"""select t, max({_ACTIVITY_SQL}),
                             coalesce(max({_ACTIVITY_SQL}) >= now() - make_interval(days => %s), false)
                        from mem.items, unnest(topics) t
                       where path = %s::ltree and topics <> '{{}}'
                       group by t""", (TRACK_ACTIVE_DAYS, path))
        return {r[0]: (r[1], r[2]) for r in c.fetchall()}


STATE_CTX_MIN = 1200      # 할 일을 버리기 전에 지금 상태 본문을 이 길이(max 의 1/3 이 더 작으면 그것)까지 줄인다
CAUTION_SHOW = 3          # 9절 4: 「## 주의」 줄 수 상한
CAUTION_MIN_WORDS = 3     # 주의 fact 와 할 일이 겹쳐야 하는 낱말(2자 이상) 수
SUB_SHOW = 3              # 9절 4: 「## 하위 경로 최근」 줄 수 상한
SUB_HOURS = 48
SUM_DAYS = 3              # 9절 4: 이 날수 안의 summary 에서 「## 현재 상태」 줄을 덧붙인다
SUM_LINES = 5
DUE_AHEAD_DAYS = 60       # 「기한」 없이 쓴 12/17 꼴 날짜는 오늘부터 이 날수 안일 때만 기한으로 본다

# 10절 6 ③: 주의 후보는 fact 의 제목에 이 말이 있는 것만(본문은 보지 않는다)
_CAUTION_SQL_RE = '금지|지우면 안|하지 않는다|주의|보존|삭제 금지'
_WAIT_RE = re.compile(r'답\s*대기|사용자\s*결정')
_DUE_KW_RE = re.compile(r'(?:기한|마감)\s*[:：]?\s*~?\s*(?:20\d{2}\s*[-/.]\s*)?(\d{1,2})\s*(?:[-/.]|월\s*)\s*(\d{1,2})(?!\d)')
_SLASH_DATE_RE = re.compile(r'(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])')
_WORD_RE = re.compile(r'[0-9A-Za-z가-힣][0-9A-Za-z가-힣_.-]*')
_JOSA = ('으로', '에서', '에게', '까지', '부터', '이랑', '하고', '은', '는', '이', '가', '을', '를', '에', '의',
         '로', '와', '과', '도', '만')
# 흔한 말 — 작업 공간 어디에나 나오는 말(모듈 · 세션 …)도 겹침으로 세지 않는다
_STOP = {'그리고', '하지', '않는다', '한다', '있다', '없다', '것', '등', '및', '위해', '위한', '대한', '통해', '경우',
         '지금', '다음', '이후', '확인', '주의', '금지', '지우면', '사용자', '이유', '정한', '사람', '결정', '여부',
         '모듈', '세션', '루트', '일감', '정리', '관련', '추가', '반영', '기록',
         # 10절 6 ③: 주의 겹침에서 빼는 흔한 낱말
         '서버', '설정', '파일', '작업', '이번', '먼저', '다시', '이미', '반드시', '진행', '완료', '처리', '내용', '결과',
         '문제', '방법', '필요', '사용', '적용', '변경', '수정', '이전', '현재', '상태', '시험', '테스트', '기준', '대상',
         '목록', '문서', '버전', '명령', '항목', '보존', '삭제', '않음', '안됨', '하지않는다'}


def _mmdd_date(m, d, today):
    """월 · 일 → 날짜. 올해로 보되 오늘보다 180일 넘게 앞이면 내년."""
    try:
        x = _dt.date(today.year, m, d)
    except ValueError:
        return None
    if x < today - _dt.timedelta(days=180):
        try:
            x = x.replace(year=today.year + 1)
        except ValueError:
            return None
    return x


def todo_due(text, today=None):
    """할 일 글의 기한(오늘 이후, 가장 이른 것) 또는 None. 9절 4.

    「기한 MM-DD」「기한 12/17」「마감 12월 20일」 꼴은 오늘 이후면 기한. 「기한」 없이 쓴 12/17 꼴은
    오늘부터 DUE_AHEAD_DAYS 일 안이고 월 · 일 중 하나는 두 자리일 때만(3/4 같은 분수를 날짜로 잘못 읽지 않게).
    """
    today = today or _dt.date.today()
    text = text or ''
    best = None
    for m in _DUE_KW_RE.finditer(text):
        x = _mmdd_date(int(m.group(1)), int(m.group(2)), today)
        if x and x >= today and (best is None or x < best):
            best = x
    for m in _SLASH_DATE_RE.finditer(text):
        if len(m.group(1)) + len(m.group(2)) < 3:      # 3/4 같은 한 자리끼리는 분수일 수 있어 날짜로 안 본다
            continue
        x = _mmdd_date(int(m.group(1)), int(m.group(2)), today)
        if x and today <= x <= today + _dt.timedelta(days=DUE_AHEAD_DAYS) and (best is None or x < best):
            best = x
    return best


def todo_order_key(r, today=None):
    """열린 할 일 순서(9절 4): 기한 있는 것(가까운 기한부터) → 「답 대기」「사용자 결정」 → 날짜(최신부터).
    r: (id, happened_on, kind, status, path, title, issue, topics, body)"""
    text = one_line(r[5]) + '\n' + (r[8] if len(r) > 8 and r[8] else '')
    due = todo_due(text, today)
    on = r[1].toordinal() if r[1] else 0
    if due:
        return (0, due.toordinal(), -on, -r[0])
    return (1 if _WAIT_RE.search(text) else 2, 0, -on, -r[0])


def content_words(text):
    """2자 이상 낱말 집합(소문자, 끝 조사 하나 뗌, 흔한 말 뺌) — 주의 절의 겹침 판단용."""
    out = set()
    for w in _WORD_RE.findall(text or ''):
        w = w.lower().rstrip('.-_')
        for j in _JOSA:
            if w.endswith(j) and len(w) - len(j) >= 2:
                w = w[:-len(j)]
                break
        if len(w) >= 2 and not w.isdigit() and w not in _STOP:
            out.add(w)
    return out


def _issues_of(*texts):
    return {'#' + m for t in texts for m in _ISSUE5_RE.findall(t or '')}


def _state_dedup_key(s):
    return re.sub(r'[\s\W_]+', '', one_line(s))[:60]


SUMMARY_VIEW_MAX = 2500   # 11절 1: 할 일 · 결정 · 사실이 없는 경로의 「지금 상태」 본문 상한
_SUMMARY_SRC_SQL = r'SESSION_SUMMARY\.md:[0-9]+$'


def summary_view(conn, path, ctx, max_chars=SUMMARY_VIEW_MAX):
    """11절 1: SESSION_SUMMARY 저장본 관례(파일 맨 위 절이 최신)로 「지금 상태」 본문을 만든다.

    ctx(최신 active context, 없으면 None)가 SESSION_SUMMARY.md:줄 에서 왔으면 그 파일, ctx 가 없으면 그 path 의
    가장 최근에 가져온 SESSION_SUMMARY 파일을 본다. ctx 가 다른 곳(wrap · 요약 훅)에서 왔으면 None(그 ctx 가 더 새것).
    그 파일의 active context · summary 항목(줄마다 가장 최근 것, 원본 파일의 그 줄 제목과 맞는 것만) 중 **줄 번호가
    가장 앞선 절**을 기준으로, 원본 파일에서 다음 같은 단계 제목 전까지의 소절 항목을 줄 순서로 붙인다. 파일 머리
    (첫 제목 앞 머리말, 파일에 하나뿐인 # 문서 제목)는 다른 절이 있으면 기준 절로 쓰지 않는다. 기준 절이 날짜 없는
    절이고 본문 빈 상위 제목(## 현재 상태 처럼 가져오기가 뺀 것)의 첫 소절이면 그 상위 제목(## 까지)을 단계로 쓴다.
    범위 안 제목의 날짜(제목에 적힌 것)는 한 가지까지만 — 둘째 날짜가 나오는 제목(다른 날 절) 앞에서 끊는다.
    ctx 가 기준 절도 소절도 아니면 끝에 「그 앞: #id 날짜 제목」 한 줄. 원본 파일을 못 읽으면 소절 없이 기준 절만.
    반환 (기준 항목 (id, happened_on, kind, status, path, title, issue, body), 본문 ≤ max_chars) 또는 None.
    """
    if ctx is not None:
        fp0, _ln = source_file(ctx[8] if len(ctx) > 8 else None)
        if not fp0 or not fp0.endswith('SESSION_SUMMARY.md'):
            return None
    with conn.cursor() as c:
        c.execute("""select id, happened_on, kind, status, path::text, title, issue, body, source from mem.items
                     where path = %s::ltree and status = 'active' and kind in ('context', 'summary')
                       and source ~ %s""", (path, _SUMMARY_SRC_SQL))
        rows = c.fetchall()
    files = {}
    for r in rows:
        fp, ln = source_file(r[8])
        if fp:
            files.setdefault(fp, []).append((ln, r))
    if ctx is not None:
        fp = fp0
    elif files:
        fp = max(files, key=lambda f: max(r[0] for _ln, r in files[f]))
    else:
        return None
    lines = files.get(fp)
    if not lines:
        return None
    fh = _md_file_heads(fp, {})
    hl = fh[1] if fh else None

    def same_head(ln, r):
        if hl is None:
            return True
        h = hl.get(ln)
        if h is None:                        # 첫 제목 앞 머리말(제목 없는 덩어리, 줄 1)
            return ln == 1
        key = _clean_head(h[1])[:20]
        return bool(key) and key in (r[5] or '')
    valid = {}                               # 줄 → 그 줄 제목과 맞는 행 중 가장 최근 것(옛 가져오기 행은 버림)
    for ln, r in lines:
        if same_head(ln, r) and (ln not in valid or r[0] > valid[ln][0]):
            valid[ln] = r
    if not valid:
        return None
    n_h1 = sum(1 for h in fh[0] if h[1] == 1) if hl is not None else 0
    stem = os.path.splitext(os.path.basename(fp))[0]

    def file_head(ln):
        """파일 머리 — 첫 제목 앞 머리말(줄 1, 제목 아님) 또는 파일에 하나뿐인 # 제목(문서 제목). 절이 아니다."""
        if hl is None:                       # 원본을 못 읽음: 가져오기가 머리말에 붙인 제목(파일 이름)으로
            return ln == 1 and (valid[ln][5] or '') == stem
        return ln not in hl or (hl[ln][0] == 1 and n_h1 == 1)
    top = min([ln for ln in valid if not file_head(ln)] or valid)
    anchor = valid[top]
    subs = []
    if hl is not None:
        heads = fh[0]
        today = _dt.date.today()
        yr = anchor[1].year if anchor[1] else today.year

        def hdate(t):
            return _heading_date(t, yr, today)[0]
        own = hdate(hl[top][1]) if top in hl else None
        lv = hl[top][0] if top in hl else 0
        idx = next((i for i, h in enumerate(heads) if h[0] == top), None)
        if idx is not None and own is None:  # 날짜 있는 절(날짜별 기록의 한 절)은 넓히지 않는다
            j = idx - 1
            while j >= 0 and 2 <= heads[j][1] < lv and heads[j][0] not in valid:
                lv = heads[j][1]             # 본문 빈 상위 제목(## 현재 상태)의 첫 소절 → 그 상위 제목 단계로
                j -= 1
        end = next((h[0] for h in heads if h[0] > top and h[1] <= lv), None) if lv else None
        # 범위 안에서 날짜가 둘째로 달라지는 제목(다른 날 절)에서 끊는다 — 날짜 하나까지만(기준 절 날짜 포함)
        seen = {own} if own else set()
        for h in heads:
            if h[0] <= top or (end is not None and h[0] >= end):
                continue
            d = hdate(h[2])
            if d is None:
                continue
            if seen and d not in seen:
                end = h[0]
                break
            seen.add(d)
        subs = [valid[ln] for ln in sorted(valid) if ln > top and (end is None or ln < end)]
    shown_ids = {anchor[0]} | {r[0] for r in subs}
    before = ''
    if ctx is not None and ctx[0] not in shown_ids:
        before = clip(f'그 앞: #{ctx[0]} {_mmdd(ctx[1])} {one_line(ctx[5])}', LINE_MAX)
    room = max_chars - (len(before) + 1 if before else 0)
    parts = [(anchor[0], (anchor[7] or '').strip())]
    for r in subs:
        h = hl.get(source_file(r[8])[1]) if hl else None
        t = clip(_clean_head(h[1]) if h else one_line(r[5]), 120)
        parts.append((r[0], f'### {t} (#{r[0]})' + ('\n' + r[7].strip() if (r[7] or '').strip() else '')))
    out = ''
    for i, (iid, txt) in enumerate(parts):
        if not txt:
            continue
        piece = ('\n' if out else '') + txt
        if len(out) + len(piece) <= room:
            out += piece
            continue
        left = len(parts) - i - 1
        mark = f'\n… memdb show {iid}' + (f' (소절 {left}개 더)' if left else '')
        keep = room - len(out) - len(mark)
        if keep >= 80:
            out += piece[:keep]
        elif len(out) + len(mark) > room:
            out = out[:max(room - len(mark), 0)]
        out = (out + mark).lstrip('\n')
        break
    if before:
        out = (out + '\n' + before) if out else before
    return anchor[:8], out


RECENT_DAYS = 7           # 11절 2: 이 날수 안에 생긴 열린 할 일은 트랙과 상관없이 「### 최근」 묶음으로 먼저
RECENT_SHOW = 5


def state_text(conn, path, max_chars=4000):
    """지금 상태 묶음(9절 4). path 는 정확히 그 path 만 본다(「하위 경로 최근」 절만 자손). 아무것도 없으면 ''.

    절 순서: 지금 상태(최신 active context + 최근 3일 summary 의 「## 현재 상태」 줄) · 주의 · 열린 할 일
    (맨 위 「### 최근」 7일 묶음 → 트랙별 묶음(트랙 없음 포함, 활동 순), 기한 → 답 대기/사용자 결정 → 최신) ·
    최근 결정(14일, 「— 이유」 앞까지) · 받은 일(아직 안 가져간 task, 13절) · 보낸 일(진행 중 · 48시간 안 끝남, 13절 2-3) ·
    하위 경로 최근(48시간). 할 일 · 결정 · 사실이 없는 경로는 지금 상태를 summary_view(SESSION_SUMMARY 맨 위 절 + 소절,
    11절 1)로. 머리 한 줄 · 꼬리 한 줄(꼬리는 늘 남긴다 — 12절: 미확인 후보 · 대체 후보 줄이 있으면 꼬리 바로 위에 함께).
    max_chars 를 넘으면 버리는 순서:
    하위 경로 최근 → 보낸 일 → 그 밖 토픽 줄 → 결정 → 주의 → (지금 상태 본문을 STATE_CTX_MIN 까지 줄임) → 할 일 →
    받은 일 → 지금 상태(요약 줄 → 본문).
    """
    today = _dt.date.today()
    with conn.cursor() as c:
        c.execute("""select id, happened_on, kind, status, path, title, issue, body, source from mem.items
                     where path = %s::ltree and kind = 'context' and status = 'active'
                     order by id desc limit 1""", (path,))
        ctx = c.fetchone()
        # r[9] = 최근 RECENT_DAYS 일 안에 생겼나(11절 2), r[10] = 활동 시각(트랙 없음 묶음의 순서)
        c.execute(f"""select id, happened_on, kind, status, path, title, issue, topics, left(coalesce(body, ''), 1000),
                             coalesce({_BORN_SQL} >= (current_date - %s)::timestamptz, false), {_ACTIVITY_SQL}
                      from mem.items where path = %s::ltree and kind = 'todo' and status = 'open'
                      order by happened_on desc nulls last, id desc""", (RECENT_DAYS, path))
        all_todos = c.fetchall()
        # 11절 1: 할 일 · 결정 · 사실이 하나도 없는 경로는 「지금 상태」를 SESSION_SUMMARY 저장본 관례로 넓혀 보인다
        bare = False
        if not all_todos:
            c.execute("""select not exists(select 1 from mem.items where path = %s::ltree
                                             and kind in ('decision', 'fact') and status = 'active')""", (path,))
            bare = c.fetchone()[0]
        sview = summary_view(conn, path, ctx) if bare else None
        activity = track_activity(conn, path) if any(r[7] for r in all_todos) else {}
        c.execute("""select id, happened_on, kind, status, path, title, issue, topics from mem.items
                     where path = %s::ltree and kind = 'decision' and status = 'active'
                       and coalesce(happened_on, created_at::date) >= current_date - 14
                     order by happened_on desc nulls last, id desc limit 8""", (path,))
        decs = c.fetchall()
        # 13절 2-3: 받은 일은 아직 안 가져간 것(open)만 — 가져간 것은 「열린 할 일」에 「task#N 진행 중」으로 보인다
        c.execute("""select id, from_path, title, status, urgent, note_id, created_at from mem.tasks
                     where to_path = %s::ltree and status = 'open' and transport = 'db'
                     order by urgent desc, id limit 15""", (path,))
        tasks = c.fetchall()
        # 13절 2-3 「보고는 DB」: 이 path 가 보낸 일 — 안 알린 끝남 · 질문 먼저, 진행 중, 48시간 안 끝남
        c.execute(f"""select {_TASK_COLS}, reported_at is null from mem.tasks
                      where from_path = %s::ltree and transport <> 'rc_in'
                        and (status in ('open', 'taken') or coalesce(finished_at, updated_at)
                                                            >= now() - make_interval(hours => %s))
                      order by (reported_at is null and (status in ('done', 'failed') or asked_at is not null)) desc,
                               (status in ('open', 'taken')) desc, id desc
                      limit 30""", (path, TASK_SENT_HOURS))
        sent_all = c.fetchall()
        c.execute(f"""select id, happened_on, body from mem.items
                      where path = %s::ltree and kind = 'summary' and status = 'active'
                        and {_ACTIVITY_SQL} >= now() - make_interval(days => %s)
                        and body ~ '현재[[:space:]]*상태'
                      order by id desc limit 5""", (path, SUM_DAYS))
        sums = c.fetchall()
        cautions_all = []
        if all_todos:
            c.execute("""select id, happened_on, kind, status, path, title, issue, topics
                         from mem.items where path = %s::ltree and kind = 'fact' and status = 'active'
                           and title ~ %s
                         order by id desc limit 200""", (path, _CAUTION_SQL_RE))
            cautions_all = c.fetchall()
        c.execute(f"""select id, happened_on, kind, status, path, title, issue, topics from mem.items
                      where path <@ %s::ltree and path <> %s::ltree
                        and ((kind in ('decision', 'context') and status = 'active')
                             or (kind = 'todo' and status = 'open'))
                        and {_BORN_SQL} >= now() - make_interval(hours => %s)
                      order by {_BORN_SQL} desc, id desc limit %s""", (path, path, SUB_HOURS, SUB_SHOW))
        subs = c.fetchall()
    notice = state_notice(conn, path)    # 12절 2·3: 미확인 후보 · 대체 후보 한 줄(꼬리 바로 위, 잘리지 않음)
    conn.rollback()
    view_body = None
    if sview:                       # 11절 1: 기준 절(파일 맨 위)이 ctx 자리에, 본문은 기준 절 + 소절(≤2500)
        ctx, view_body = sview

    # 열린 할 일: (오래됨) 은 빼고, 제목이 같은 것(wrap · 요약 · 이관이 따로 넣은 것)은 하나만, 9절 4 순서로
    all_todos = sorted(all_todos, key=lambda r: todo_order_key(r, today))
    old_n, seen, todos = 0, set(), []
    for r in all_todos:
        t = one_line(r[5])
        if t.startswith('(오래됨)'):
            old_n += 1
            continue
        k = re.sub(r'[\s\W_]+', '', t)[:40]
        if k in seen:
            continue
        seen.add(k)
        todos.append(r)
    todo_total = len(todos)

    # 최근 요약의 「## 현재 상태」 줄(지금 상태 본문에 이미 있는 줄은 뺀다)
    sum_id, sum_on, sum_lines = None, None, []
    ctx_keys = set()
    if ctx:
        ctx_keys = {_state_dedup_key(re.sub(r'^\s*[-*+•]\s*', '', ln))
                    for ln in [ctx[5]] + (ctx[7] or '').split('\n') if ln.strip()}
    for sid_, son, sbody in sums:
        cur = parse_blocks(sbody).get('현재 상태') or []
        if not cur:
            continue
        sum_id, sum_on = sid_, son
        for x in cur:
            _ts, x2 = split_topic_tag(x)
            k = _state_dedup_key(x2)
            if not k or k in ctx_keys or any(k in ck or ck in k for ck in ctx_keys if len(ck) >= 8 and len(k) >= 8):
                continue
            ctx_keys.add(k)
            sum_lines.append(clip('- ' + one_line(x), LINE_MAX))
            if len(sum_lines) >= SUM_LINES:
                break
        break
    if not (ctx or todos or decs or tasks or sent_all or sum_lines or notice):
        return ''

    def item(r, skip_topic=None, cut_reason=False):
        ts = [t for t in (r[7] if len(r) > 7 and isinstance(r[7], list) else []) if t != skip_topic]
        return '- ' + fmt_item_line(r, topics=ts, cut_reason=cut_reason)

    # ---- 열린 할 일 묶음: [('g', 머리) | ('i', 줄, id) | ('o', 그 밖 줄)]
    todo_entries, shown_rows = [], []
    if todos:
        # 10절 6 ①: 할 일은 한 번만 — 첫 토픽(그 항목 topics[1]) 묶음에만 낸다. 「열림 N」 은 그 토픽을 가진
        # 열린 할 일 전부(다른 토픽이 첫째인 것 포함)
        by_track, n_track, untracked = {}, {}, []
        for r in todos:
            if r[7]:
                by_track.setdefault(r[7][0], []).append(r)
                for t in r[7]:
                    n_track[t] = n_track.get(t, 0) + 1
            else:
                untracked.append(r)
        NONE_T = '(트랙 없음)'
        RECENT_G = '\x00recent'          # 「최근」 묶음 표시(토픽 이름에는 \x00 이 올 수 없다)
        cnt = dict(n_track)
        cnt[NONE_T] = len(untracked)
        # 11절 2: 최근 RECENT_DAYS 일 안에 생긴 할 일은 트랙과 상관없이 「### 최근」 묶음(≤ RECENT_SHOW)으로 먼저.
        # 여기 낸 것은 아래 트랙 묶음에서 뺀다(한 번만). 트랙 묶음 「열림 N」 은 그대로 그 트랙 전부
        recent_all = [r for r in todos if len(r) > 9 and r[9]]
        recent_rows = recent_all[:RECENT_SHOW]
        recent_ids = {r[0] for r in recent_rows}
        live = [t for t in by_track if activity.get(t, (None, False))[1]]
        rest = [t for t in n_track if t not in live]
        # 11절 2: 트랙 없음 묶음도 다른 트랙과 같이 활동 시각 순서에 끼운다(예전처럼 늘 맨 끝이면 표시 상한에 걸려
        # 숨었다). 활동 시각 = 그 묶음 열린 할 일 중 가장 늦은 것
        none_act = max((r[10] for r in untracked if len(r) > 10 and r[10] is not None), default=None)
        order = [(activity[t][0], t, t) for t in live]
        if untracked:
            order.append((none_act, '', None))
        order.sort(key=lambda x: (x[0] is not None, x[0] or _dt.datetime.min.replace(tzinfo=_dt.timezone.utc),
                                  x[1]), reverse=True)
        groups = []
        if recent_rows:
            groups.append((RECENT_G, f'### 최근 ({RECENT_DAYS}일 안 열림 {len(recent_all)})', recent_rows))
        for _a, _n, t in order:
            src = by_track[t] if t is not None else untracked
            rows = [r for r in src if r[0] not in recent_ids]
            if not rows:                    # 전부 「최근」 묶음에 냄
                continue
            groups.append((t, f'### {t if t is not None else NONE_T} (열림 {cnt[t if t is not None else NONE_T]})',
                           rows))

        # 기한 있는 할 일이 든 묶음을 앞으로(가까운 기한부터) — 기한 할 일이 맨 위에 오게(9절 4). 기한이 없으면
        # 「최근」 묶음이 맨 위(11절 2)
        def gkey(ix_g):
            ix, (t, _h, rows) = ix_g
            k = todo_order_key(rows[0], today)
            if k[0] == 0:
                return (0, k[1], 0 if t == RECENT_G else 1, ix)
            return (1 if t == RECENT_G else 2, 0, 0, ix)
        groups = [g for _ix, g in sorted(enumerate(groups), key=gkey)]
        shown = set()
        for t, head_line, rows in groups:
            lines = []
            for r in rows[:RECENT_SHOW if t == RECENT_G else TRACK_SHOW]:
                if len(shown) >= TODO_SHOW:
                    break
                shown_rows.append(r)
                shown.add(r[0])
                lines.append(('i', item(r, skip_topic=None if t == RECENT_G else t), r[0]))
            if lines:
                todo_entries.append(('g', head_line))
                todo_entries += lines
            elif t != RECENT_G:             # 10절 6 ②: 줄이 0개인 토픽 머리는 내지 않고 「그 밖」 줄로
                rest.append(t if t is not None else NONE_T)
        rest = sorted(set(rest), key=lambda t: (-cnt[t], t))
        if rest:        # 묶음이 하나도 없어도(모든 트랙이 비활동) 이 줄과 할 일 절 머리는 낸다
            todo_entries.append(('o', clip('그 밖: ' + ' · '.join(f'{t} {cnt[t]}' for t in rest),
                                           LINE_MAX)))

    # ---- 주의: 표시되는 할 일과 일감 번호 또는 낱말 3개 이상이 겹치는 active fact(금지 · 주의 …)
    cau_lines = []
    if cautions_all and shown_rows:
        tinfo = [(_issues_of(r[5]) | ({r[6]} if r[6] else set()), content_words(r[5])) for r in shown_rows]
        scored = []
        for f in cautions_all:                       # 10절 6 ③: 겹침도 제목(+ issue 칸)으로만
            fi = _issues_of(f[5]) | ({f[6]} if f[6] else set())
            fw = content_words(f[5])
            best = 0
            for ti, tw in tinfo:
                if fi & ti:
                    best = max(best, 100)
                n = len(fw & tw)
                if n >= CAUTION_MIN_WORDS:
                    best = max(best, n)
            if best:
                scored.append((-best, -f[0], f))
        cau_lines = [item(f) for _a, _b, f in sorted(scored)[:CAUTION_SHOW]]

    dec_lines = [item(r, cut_reason=True) for r in decs]
    task_lines = []
    for t in tasks:
        note = f' (note#{t[5]})' if t[5] else ''
        urg = '[긴급] ' if t[4] else ''
        task_lines.append(clip(f'- task#{t[0]} {t[6]:%m-%d} {t[3]} {urg}from {t[1]}  {one_line(t[2])}{note}',
                               LINE_MAX))
    # 보낸 일: 「- task#12 → 받는곳 상태 …」(받은 일 줄과 꼴이 달라야 state_task_ids 가 가른다)
    sent_lines = [_sent_line(r) for r in sent_all[:TASK_SENT_SHOW]]
    sent_total = len(sent_all)
    sub_lines = [item(r) for r in subs]

    head = f'[memdb 상태 — {path} · {_dt.datetime.now():%Y-%m-%d %H:%M}]'
    footer = state_footer(path)                       # 꼬리 한 줄은 잘리지 않게 먼저 자리를 잡는다
    if notice:
        footer = clip(notice, LINE_MAX) + '\n' + footer
    limit = max(max_chars - len(footer) - 1, 0)

    ctx_head, ctx_body = None, ''
    if ctx:
        ctx_body = view_body if view_body is not None else (ctx[7] or '').strip()
        ttl = one_line(ctx[5])
        dup = bool(ctx_body) and ttl[:60] in one_line(ctx_body.split('\n', 1)[0])   # 제목이 본문 첫 줄과 같으면 한 번만
        ctx_head = f'## 지금 상태 (#{ctx[0]} {_mmdd(ctx[1])})' + ('' if dup else f' {ttl}')
    elif sum_lines:
        ctx_head = f'## 지금 상태 (요약 #{sum_id} {_mmdd(sum_on)})'
    sum_head = f'(최근 요약 #{sum_id} {_mmdd(sum_on)} 의 현재 상태)' if ctx else None

    def section(title, lines, total=None):
        if not lines:
            return []
        n = f'{total} · 표시 {len(lines)}' if total is not None and total > len(lines) else f'{len(lines)}'
        return [title.format(n=n)] + lines

    def render(body=None):
        body = ctx_body if body is None else body
        parts = [head]
        if ctx_head and (ctx or sum_lines):
            parts.append(ctx_head)
            if body:
                parts.append(body)
            if sum_lines:
                if sum_head:
                    parts.append(sum_head)
                parts += sum_lines
        parts += section('## 주의 ({n})', cau_lines)
        if todo_entries:
            n_shown = len({e[2] for e in todo_entries if e[0] == 'i'})
            more = f' · 표시 {n_shown}' if todo_total > n_shown else ''
            olds = f' · 오래됨 {old_n} 제외' if old_n else ''
            parts.append(f'## 열린 할 일 ({todo_total}{more}{olds} — 전부: memdb find --kind todo -n 300)')
            parts += [e[1] for e in todo_entries]
        parts += section('## 최근 결정 (14일, {n})', dec_lines, len(decs))
        parts += section('## 받은 일 ({n} — memdb task take ID)', task_lines, len(tasks))
        parts += section(f'## 보낸 일 (진행 · {TASK_SENT_HOURS}시간 안 끝남, {{n}})', sent_lines, sent_total)
        parts += section(f'## 하위 경로 최근 ({SUB_HOURS}시간, {{n}})', sub_lines)
        return '\n'.join(parts)

    def cut_body(b, n):
        mark = f'\n… (잘림, memdb show {ctx[0]})'
        if n < len(mark) + 40:
            return ''
        return b if len(b) <= n else b[:n - len(mark)] + mark

    # 지금 상태 본문: 하위 경로 최근 · 그 밖 · 결정 · 주의를 다 버리기 전에는 자르지 않는다(9절 4). 그래도 넘치면
    # 할 일을 버리기 전에 본문을 STATE_CTX_MIN(또는 max 의 1/3)까지만 줄이고(긴 본문이 할 일을 다 밀어내지 않게 —
    # 판정 기준 4 「열린 todo 가 들어 있음」), 할 일 · 받은 일 · 요약 줄을 버린 뒤에야 그 아래로 자른다.
    ctx_floor = min(STATE_CTX_MIN, limit // 3)

    def shrink_body(over):
        nonlocal ctx_body
        if not ctx_body or len(ctx_body) <= ctx_floor:
            return False
        ctx_body = cut_body(ctx_body, max(ctx_floor, len(ctx_body) - over))
        return True

    def drop_todo():
        while todo_entries:
            e = todo_entries.pop()
            if e[0] == 'i':
                break
        while todo_entries and todo_entries[-1][0] == 'g':
            todo_entries.pop()

    def drop_one(over):
        """버리는 순서대로 한 줄 버린다(또는 본문을 바닥까지 줄인다). 버릴 것이 없으면 False."""
        if sub_lines:
            sub_lines.pop()
        elif sent_lines:
            sent_lines.pop()
        elif any(e[0] == 'o' for e in todo_entries):
            todo_entries[:] = [e for e in todo_entries if e[0] != 'o']
        elif dec_lines:
            dec_lines.pop()
        elif cau_lines:
            cau_lines.pop()
        elif shrink_body(over):
            pass
        elif any(e[0] == 'i' for e in todo_entries):
            drop_todo()
        elif task_lines:
            task_lines.pop()
        elif sum_lines:
            sum_lines.pop()
        else:
            return False
        return True

    text = render()
    while len(text) > limit and drop_one(len(text) - limit):
        text = render()
    if len(text) > limit and ctx_body:
        ctx_body = cut_body(ctx_body, len(ctx_body) - (len(text) - limit))
        text = render()
    if len(text) > limit:
        text = text[:max(limit - 1, 0)] + '…'
    text = text + '\n' + footer
    return text[:max_chars] if len(text) > max_chars else text


# ---------------------------------------------------------------- notes

def note_put(conn, path, title, body, session_id=None, commit=True):
    if not body:
        raise MemdbError('본문이 비었음 (표준입력으로 넣는다)')
    with conn.cursor() as c:
        c.execute("""insert into mem.notes(path, title, body, session_id)
                     values (%s::ltree, %s, %s, %s) returning id""",
                  (path, clip(one_line(redacted(title)), 200), redacted(body.replace('\x00', '')), session_id))
        nid = c.fetchone()[0]
    if commit:
        conn.commit()
    return nid


def note_get(conn, nid, start=0, length=4000):
    with conn.cursor() as c:
        c.execute('select id, path, title, body, created_at from mem.notes where id = %s', (nid,))
        r = c.fetchone()
    conn.rollback()
    if not r:
        raise MemdbError(f'note#{nid} 없음')
    body = r[3]
    seg = body[start:start + length]
    end = start + len(seg)
    head = f'note#{r[0]} {r[4]:%m-%d} {r[1]}  {one_line(r[2])}  [{start}–{end} / 전체 {len(body)}자]'
    out = [head, seg]
    if end < len(body):
        out.append(f'… (남음: memdb note get {r[0]} --from {end})')
    return '\n'.join(out)


# ---------------------------------------------------------------- tasks (13절 — 세션 간 일 시키기, 0.8.0)
#
# 비용 모형(13절): 메시지 한 통 = 보내는 쪽 요청(문맥 재읽기 + 본문을 출력으로) + 받는 쪽 턴(문맥 재읽기 + 본문이 계속 남음)
# (+ 답장이면 한 번 더). 그래서 본문은 DB(note)에 한 번만 쓰고, 여러 수신자는 같은 note 를 가리키며, 깨우기는 내장
# SendMessage 로 「task#12」 한 줄만 보낸다. 답장 대신 받는 쪽은 `task done`(DB), 보낸 쪽은 notify_when_idle · 다음 입력의
# 훅 한 줄 · 상태 「보낸 일」 로 결과를 본다.

TASK_BODY_MAX = 2000       # task take 기본 본문 길이
TASK_LINE_MAX = 300        # 훅이 붙이는 한 줄 상한
TASK_WAKE_BODY = 1500      # 신호(task#N)로 깨운 입력에 훅이 붙이는 본문 상한(그 일은 가져감 처리 — take 요청 한 번을 아낀다)
TASK_RESULT_INLINE = 300   # done/fail --result 가 이보다 길거나 여러 줄이면 note 로 두고 첫 줄 + note 번호만
TASK_SENT_SHOW = 5         # 상태 「보낸 일」 줄 수
TASK_SENT_HOURS = 48       # 상태 「보낸 일」 에 끝난 일을 보이는 시간
WHO_HOURS = 72             # memdb who 가 보는 범위(마지막 활동)
WHO_BUSY_STALE_MIN = 30    # UserPromptSubmit 뒤 Stop 없이 이만큼 지나면 「일함?」(끊겼을 수 있음)
CC_SOCKS = cfg.get('MEMDB_CC_SOCKS') or '/tmp/cc-socks'   # 내장 SendMessage 주소 uds:<여기>/<pid>.sock
_TASK_REF_RE = re.compile(r'(?<![\w#])task#(\d{1,12})(?!\d)')
_WAKE_GENERIC_RE = re.compile(r'memdb\s*일')


def split_paths(v):
    """'a,b c' · ['a', 'b,c'] → ['a', 'b', 'c'] (빈 것 · 겹침 뺌)."""
    if v is None:
        return []
    items = v if isinstance(v, (list, tuple)) else [v]
    out = []
    for x in items:
        for p in re.split(r'[,\s]+', str(x)):
            if p and p not in out:
                out.append(p)
    return out


def session_path(conn, session_id=None, cwd=None):
    """명령을 부른 세션의 path(처음 연 폴더 — sessions.path 는 처음 값을 지킨다). Bash 로 다른 폴더에 cd 해도
    바뀌지 않게(13절: 보낸 일의 끝남 한 줄 · 상태 「보낸 일」은 훅이 세션 path 로 찾는다).
    순서: 세션 id(CLAUDE_SESSION_ID · MEMDB_SESSION, 조상이 claude 일 때만 CLAUDE_CODE_SESSION_ID 도)의 sessions.path
    → 조상 claude 프로세스(find_claude_pid — 셸만 건너 찾음)의 가장 최근 세션 path → CLAUDE_PROJECT_DIR(연 폴더 그대로)
    → cwd 의 가장 가까운 claude-sessions. CLAUDE_CODE_SESSION_ID 를 조상이 claude 일 때만 보는 것은 시험 · 스크립트가
    물려받은 실세션 id 로 실세션의 「보낸 일」에 섞이지 않게."""
    try:
        pid = find_claude_pid(depth=5)
    except Exception:
        pid = None
    sids = [session_id or os.environ.get('CLAUDE_SESSION_ID') or os.environ.get('MEMDB_SESSION')]
    if pid:
        sids.append(os.environ.get('CLAUDE_CODE_SESSION_ID'))
    with conn.cursor() as c:
        r = None
        for sid in [s for s in sids if s]:
            c.execute('select path::text from mem.sessions where session_id = %s and path is not null', (sid,))
            r = c.fetchone()
            if r:
                break
        if not r and pid:
            c.execute("""select path::text from mem.sessions where claude_pid = %s and path is not null
                          order by coalesce(last_event_at, last_seen_at, started_at) desc limit 1""", (pid,))
            r = c.fetchone()
    conn.rollback()
    if r and r[0]:
        return r[0]
    pd = os.environ.get('CLAUDE_PROJECT_DIR')
    if pd and os.path.isdir(pd):
        return dir_to_ltree(pd)
    return path_for_cwd(cwd)


def _ltree_dir(base, labels):
    """base 폴더 아래 labels(ltree 라벨)를 차례로 따라간 폴더 — 없으면 None. 폴더 이름이 라벨과 글자 그대로 같지 않으면
    (sanitize_label 로 바뀐 이름) 그 층의 이름들을 sanitize_label 로 맞춰 본다."""
    cur = base
    for lb in labels:
        nxt = os.path.join(cur, lb)
        if not os.path.isdir(nxt):
            try:
                names = os.listdir(cur)
            except OSError:
                return None
            nxt = next((os.path.join(cur, x) for x in sorted(names)
                        if sanitize_label(x) == lb and os.path.isdir(os.path.join(cur, x))), None)
            if not nxt:
                return None
        cur = nxt
    return cur


def _roots_subtree_dir(path, roots):
    """path 가 roots 의 /** 줄 아래(줄 자신이 아님)로만 덮일 때: (그 줄 폴더 아래 path 에 맞는 폴더가 있나, 줄 폴더).
    줄 자신과 같거나(폴더를 적은 줄) /** 아래가 아니면 None."""
    hit = None
    for _s, d, rec in roots or []:
        for lt in root_ltrees(d):
            if path == lt:
                return None
            if rec and path.startswith(lt + '.') and hit is None:
                hit = (d, path[len(lt) + 1:].split('.'))
    if not hit:
        return None
    d, labels = hit
    found = _ltree_dir(d, labels)
    return (bool(found) and dir_to_ltree(found) == path), d


def task_target_problem(path, roots=None, conn=None):
    """받는 path 가 훅의 주입 대상(memdb_hook.inject_enabled 와 같은 기준: 범위 파일 conf/memdb_roots 에 덮임 —
    설정 MEMDB_INJECT=0(기록만)은 기기 전체 설정이라 여기서 보지 않는다)인가. 아니면 그 세션은 훅이 건너뛰어
    일 한 줄 · 「받은 일」을 받지 못한다(일이 open 으로 남음). memdb_roots 의 /** 아래 path 는 그 폴더가 있거나 이 DB 에 그 path 의 세션 기록(conn 을
    줄 때)이 있어야 한다 — 오타 path 로 보낸 일이 받을 세션 없이 open 으로 남지 않게(12-17 검토 결함).
    맞으면 None, 아니면 이유 한 줄."""
    roots = read_roots() if roots is None else roots
    if roots_match(path, roots):
        sub = _roots_subtree_dir(path, roots)
        if sub is None or sub[0]:
            return None
        if conn is not None and session_recorded(conn, path):
            return None
        rel = '/'.join(path.split('.')[1:]) if path.startswith(WS_LABEL + '.') else path
        return (f'{path} 는 memdb_roots 의 {sub[1]}/** 아래지만 맞는 폴더(예: {WS}/{rel})도 이 DB 의 세션 기록도 없음 '
                '— 그 path 로 열릴 세션이 없어 일이 open 으로 남음(오타?)')
    labels = path.split('.')
    if foreign_label(path):
        # 다른 기기 path(9절 — DB 를 함께 쓰는 노트북 MEMDB_WS_LABEL=lap): 받는지는 그 기기의 범위 파일이 정한다.
        # 이 DB 에 그 path 의 세션 기록이 있으면 그 기기 훅이 돌고 있는 것(12-17 검토 결함 — 기록이 있어도 거절하던 것)
        if conn is not None and session_recorded(conn, path):
            return None
        return (f'{path} 는 다른 기기 path({labels[0]} — 이 기기는 {WS_LABEL})인데 이 DB 에 그 path 의 세션 기록 없음 '
                '— 그 기기에서 그 방을 한 번 연 뒤 보내거나, DB 를 함께 쓰는 기기면 --transport db(또는 conf/transport 에 '
                f'「{labels[0]} db」), 아니면 --transport rc')
    if roots and labels[0] == WS_LABEL:           # 폴더 글자로도(roots 줄이 링크 경로인 경우 — 훅 in_roots 와 같게)
        d = os.path.join(WS, *labels[1:])
        if os.path.isdir(d) and dir_to_ltree(d) == path and roots_cover_dir(d, roots):
            return None
    return f'{path} 는 memdb 범위 밖(conf/memdb_roots) — 그 세션은 일을 받지 못함'


def foreign_label(path):
    """다른 기기 path 인가: 첫 라벨이 이 기기의 MEMDB_WS_LABEL 도 'ext'(이 기기 워크스페이스 밖)도 아님.
    9절처럼 DB 를 함께 쓰는 노트북이 MEMDB_WS_LABEL=lap 을 두면 그 기기 세션은 lap.… 로 기록된다 — 이 기기의
    conf/memdb_roots 로는 그 세션이 일을 받는지 판정할 수 없다."""
    return str(path).split('.', 1)[0] not in (WS_LABEL, 'ext')


def _task_note(conn, from_path, title, body, session_id, cache):
    """본문 → note(가린 뒤). 같은 본문은 한 번만(cache: 본문 해시 → note id)."""
    body = redacted(body.replace('\x00', ''))
    key = item_hash('task-note', body)
    if cache is not None and key in cache:
        return cache[key]
    with conn.cursor() as c:
        c.execute("""insert into mem.notes(path, title, body, session_id)
                     values (%s::ltree, %s, %s, %s) returning id""",
                  (from_path, clip('task: ' + title, 200), body, session_id))
        nid = c.fetchone()[0]
    if cache is not None:
        cache[key] = nid
    return nid


def _priority(priority=None, urgent=False):
    """우선순위 정하기: priority 를 주면 그것(urgent · normal · low), 아니면 urgent 참이면 urgent, 아니면 normal."""
    if priority:
        if priority not in TASK_PRIORITIES:
            raise MemdbError(f'priority 오류: {priority} ({" · ".join(TASK_PRIORITIES)})')
        return priority
    return 'urgent' if urgent else 'normal'


def task_put(conn, from_path, to_paths, title, body=None, note_id=None, urgent=False, from_session=None,
             commit=True, note_cache=None, priority=None, transports=None, batch_id=None):
    """일 넣기. 본문은 note 하나 — 수신자가 여럿이면 task 가 여럿이고 모두 같은 note 를 가리킨다.
    제목 · 본문은 가린 뒤 넣는다. transports: {path: 'db'|'rc'}(없으면 db). batch_id: 묶음 번호(없으면 이번 첫 id —
    배달원의 끝남 묶음 알림 단위). 반환 [(task id, to_path)]."""
    to_paths = split_paths(to_paths)
    if not to_paths:
        raise MemdbError('--to 가 비었음')
    title = clip(one_line(redacted(title or '')), 200)
    if not title:
        raise MemdbError('title 이 비었음')
    if body is not None and not body.strip():
        body = None
    if body and note_id:
        raise MemdbError('본문과 --note 중 하나만')
    prio = _priority(priority, urgent)
    transports = transports or {}
    with conn.cursor() as c:
        if note_id:
            c.execute('select 1 from mem.notes where id = %s', (note_id,))
            if not c.fetchone():
                raise MemdbError(f'note#{note_id} 없음')
        elif body:
            note_id = _task_note(conn, from_path, title, body, from_session, note_cache)
        out = []
        for p in to_paths:
            tr = transports.get(p) or 'db'
            if tr not in ('db', 'rc'):
                raise MemdbError(f'transport 오류: {tr} (db · rc)')
            c.execute("""insert into mem.tasks(from_path, to_path, from_session, title, note_id, urgent, priority,
                                               transport, status)
                         values (%s::ltree, %s::ltree, %s, %s, %s, %s, %s, %s, 'open') returning id""",
                      (from_path, p, from_session, title, note_id, prio == 'urgent', prio, tr))
            out.append((c.fetchone()[0], p))
        c.execute('update mem.tasks set batch_id = %s where id = any(%s)',
                  (batch_id or out[0][0], [t for t, _ in out]))
    if commit:
        conn.commit()
    return out


def task_put_batch(conn, from_path, text, from_session=None, resolve=None):
    """표준입력 JSON lines — 줄마다 {"to": "a,b" 또는 [..], "title": .., "body"?: .., "note"?: id, "urgent"?: bool,
    "priority"?: urgent|normal|low, "transport"?: db|rc|auto}. 한 트랜잭션, 같은 본문은 note 하나, 모두 한 묶음(batch_id).
    resolve(p[, transport]) 는 path 또는 (path, transport) 를 돌려준다. 반환 [(task id, to_path)]."""
    resolve = resolve or (lambda p, tr=None: p)
    recs = []
    for n, ln in enumerate((text or '').splitlines(), 1):
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
        except ValueError as e:
            raise MemdbError(f'{n}번째 줄 JSON 오류: {e}')
        if not isinstance(d, dict) or not d.get('to') or not d.get('title'):
            raise MemdbError(f'{n}번째 줄: to · title 필요')
        recs.append((n, d))
    if not recs:
        raise MemdbError('넣을 줄이 없음')
    cache, out = {}, []
    try:
        for n, d in recs:
            try:
                tos, modes = [], {}
                for p in split_paths(d['to']):
                    r = resolve(p, d['transport']) if d.get('transport') else resolve(p)
                    if isinstance(r, tuple):
                        modes[r[0]] = r[1]
                        r = r[0]
                    tos.append(r)
                nid = parse_id(str(d['note'])) if d.get('note') else None
                for tid, p in task_put(conn, from_path, tos, d['title'], body=d.get('body'), note_id=nid,
                                       urgent=d.get('urgent'), from_session=from_session, commit=False,
                                       note_cache=cache, priority=d.get('priority'), transports=modes,
                                       batch_id=out[0][0] if out else None):
                    out.append((tid, p))
            except MemdbError as e:
                raise MemdbError(f'{n}번째 줄 {e}')
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return out


def task_send(conn, from_path, to_path, title, body=None, note_id=None, urgent=False, to_session=None):
    """예전 꼴(0.7.0 `task send`) — task_put 하나. 반환 task id."""
    return task_put(conn, from_path, [to_path], title, body=body, note_id=note_id, urgent=urgent)[0][0]


# ---- 0.8.1 전송 방식(transport, 13절 2-1) — 다른 기기는 DB 를 네트워크로 열지 않고 Remote Control 압축 본문

TRANSPORT_FILE = cfg.get('MEMDB_TRANSPORT_FILE')          # 기본 $MEMDB_HOME/conf/transport
WAKE_TARGETS_FILE = cfg.get('MEMDB_WAKE_TARGETS')        # 기본 $MEMDB_HOME/conf/wake_targets
RC_MAX = 1500              # rc 압축 글(머리 포함) 상한(13절 2 — 넘으면 요점만, 원본은 보낸 쪽 note)
RC_REPORT_MAX = 200        # 받는 쪽 한 줄 보고 상한
DISPATCH_HB_KEY = 'dispatch_heartbeat'
DISPATCH_ALIVE_S = 90      # 배달원 박동이 이 초 안이면 살아 있다고 본다(박동 30초마다)
_LTREE_RE = re.compile(r'^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$')
# rc 머리 `[task#12 ws.proj · 제목 · note#34]` · 한 줄 보고 `[task#12 끝 — 결과]`(끝 · 실패 · 질문)
_RC_HEAD_RE = re.compile(r'^\[task#(\d{1,12}) ([A-Za-z0-9_.\-]+) · (.+?)(?: · note#(\d{1,12}))?\]\s*$')
_RC_REPORT_RE = re.compile(r'^\s*\[task#(\d{1,12}) (끝|실패|질문) — (.*?)\]\s*$', re.M)
_RC_REPORT_KIND = {'끝': 'done', '실패': 'failed', '질문': 'question'}
_RC_WORD = {'done': '끝', 'failed': '실패', 'question': '질문'}
_XS_RE = re.compile(r'<cross-session-message([^>]*)>(.*?)(?:</cross-session-message>|\Z)', re.S)
_XS_FROM_RE = re.compile(r'\bfrom="([^"]*)"')
_RC_KEEP_RE = re.compile(r'^\s*(?:#{1,6}\s|[-*+•]\s|\d{1,2}[.)]\s|\*\*|\[)')


def _conf_lines(fp):
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith('#'):
            out.append(s)
    return out


def read_transport(fp=None):
    """conf/transport(설정 MEMDB_TRANSPORT_FILE): 줄마다 `path접두 db|rc [SendMessage 주소]`, # 로 시작하면 주석.
    접두는 그 path 와 그 아래(끝의 `.*` · `/**` 는 떼고 본다). 반환 [(접두, 방식, 주소 또는 None)] — 긴 접두 먼저."""
    out = []
    for s in _conf_lines(fp or cfg.get('MEMDB_TRANSPORT_FILE') or TRANSPORT_FILE):
        parts = s.split()
        if len(parts) < 2 or parts[1] not in ('db', 'rc'):
            continue
        pre = re.sub(r'(?:\.\*|/\*\*)$', '', parts[0])
        if _LTREE_RE.match(pre):
            out.append((pre, parts[1], parts[2] if len(parts) > 2 else None))
    out.sort(key=lambda x: -len(x[0].split('.')))
    return out


def _covers(pre, path):
    return path == pre or path.startswith(pre + '.')


def session_recorded(conn, path):
    """이 DB 에 그 path 의 세션 기록이 있나(같은 DB 에 붙은 기기 — transport 자동 판정).
    rollback 하지 않는다 — `task put --batch` 가 한 트랜잭션 안에서 줄마다 부른다(앞 줄의 note 가 사라지지 않게)."""
    with conn.cursor() as c:
        c.execute('select exists(select 1 from mem.sessions where path = %s::ltree)', (path,))
        return c.fetchone()[0]


def transport_for(conn, path, forced=None, rules=None):
    """받는 path 의 전송 방식(13절 2-1). 반환 (방식 db|rc|None, 근거, SendMessage 주소 또는 None).

    forced(db · rc)면 그것. 아니면 conf/transport 의 가장 긴 접두 줄. 거기 없으면 자동: 이 DB 에 그 path 의 세션이
    기록돼 있으면 db(같은 DB 에 붙은 기기), 없어도 memdb 범위(주입 대상) 안이면 db(아직 안 연 모듈 — 열면 상태
    「받은 일」에 보임). 둘 다 아니면 None — 오타인지 다른 기기인지 알 수 없어 부른 쪽이 거절하고
    `--transport rc` · conf/transport 를 안내한다(0.8.0 의 「범위 밖 거절」을 지킨다)."""
    rules = read_transport() if rules is None else rules
    hit = next(((pre, mode, addr) for pre, mode, addr in rules if _covers(pre, path)), None)
    if forced and forced != 'auto':
        if forced not in ('db', 'rc'):
            raise MemdbError(f'transport 오류: {forced} (auto · db · rc)')
        return forced, '지정', hit[2] if hit else None
    if hit:
        return hit[1], f'conf/transport {hit[0]}', hit[2]
    if session_recorded(conn, path):
        return 'db', '자동(세션 기록 있음)', None
    if task_target_problem(path, conn=conn) is None:
        return 'db', '자동(범위 안)', None
    return None, '자동(세션 기록 없음 · 범위 밖)', None


def compress_body(body, room):
    """rc 압축 본문(13절 2): 줄 끝 공백 · 빈 줄 · 줄 안 겹친 공백을 걷는다. 그래도 room 자를 넘으면 요점(첫 줄 + 제목 ·
    글머리 · 번호 줄)으로, 그래도 넘거나 요점이 너무 적으면 앞에서 줄 단위로 자른다. 반환 (글, 줄였나)."""
    lines = []
    for ln in (body or '').replace('\r', '').split('\n'):
        ln = ln.rstrip()
        if not ln.strip():
            continue
        ind = len(ln) - len(ln.lstrip(' \t'))
        lines.append(ln[:ind] + re.sub(r'[ \t]{2,}', ' ', ln[ind:]))
    text = '\n'.join(lines)
    room = max(room, 0)
    if len(text) <= room:
        return text, False
    keep = [ln for i, ln in enumerate(lines) if i == 0 or _RC_KEEP_RE.match(ln)]
    gist = '\n'.join(keep)
    src = gist if len(keep) >= 3 and len(gist) >= room // 3 else text
    if len(src) <= room:
        return src, True
    out, n = [], 0
    for ln in src.split('\n'):
        add = len(ln) + (1 if out else 0)
        if n + add > room:
            break
        out.append(ln)
        n += add
    if not out:
        return src[:room], True
    return '\n'.join(out), True


def rc_message(conn, tid, max_chars=RC_MAX):
    """rc 대상에 보낼 압축 글: 머리 `[task#12 보낸곳 · 제목 · note#34]` + 압축 본문, 전체 ≤ max_chars.
    줄였으면 끝에 `…(요점만 — 전체 N자는 보낸 쪽 note#34)`. 받는 쪽 훅 · `task put --from-message` 가 이 머리를 알아본다."""
    with conn.cursor() as c:
        t = _task_row(c, tid)
        body = _note_body(c, t['note_id'])
    conn.rollback()
    nid = t['note_id']
    head = clip(f'[task#{tid} {t["from_path"] or "?"} · {one_line(t["title"])}', max(max_chars // 3, 40)) \
        + (f' · note#{nid}' if nid else '') + ']'
    if not body or not body.strip():
        return head[:max_chars]
    tail = f'\n…(요점만 — 전체 {len(body)}자는 보낸 쪽 note#{nid})'
    txt, cut = compress_body(body, max_chars - len(head) - 1)
    if cut:
        txt, _ = compress_body(body, max_chars - len(head) - 1 - len(tail))
        txt += tail
    return (head + '\n' + txt)[:max_chars]


def cross_messages(text):
    """입력 글 → [(보낸 주소 또는 None, 메시지 안 글)]. <cross-session-message> 가 없으면 글 전체를 하나로(표준입력 ·
    파일로 받은 압축 글)."""
    text = text or ''
    out = [(((_XS_FROM_RE.search(m.group(1)) or [None, None])[1]) or None, m.group(2)) for m in _XS_RE.finditer(text)]
    if not out and text.strip():
        out = [(None, text)]
    return out


def parse_rc_task(inner):
    """메시지 안 글의 첫 글 줄이 rc 머리면 {id, from, title, note, body}, 아니면 None."""
    lines = (inner or '').replace('\r', '').split('\n')
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return None
    m = _RC_HEAD_RE.match(lines[i].strip())
    if not m:
        return None
    return {'id': int(m.group(1)), 'from': m.group(2), 'title': m.group(3),
            'note': int(m.group(4)) if m.group(4) else None, 'body': '\n'.join(lines[i + 1:]).strip()}


def rc_report_line(ext_id, kind, text):
    """받는 쪽 한 줄 보고 `[task#12 끝 — 결과]`(kind done · failed · question), ≤ RC_REPORT_MAX."""
    head = f'[task#{ext_id} {_RC_WORD[kind]} — '
    return clip(head + one_line(text or '-'), RC_REPORT_MAX - 1) + ']'


def rc_ext_id(t):
    """rc_in 일의 보낸 쪽 task 번호(ext_ref 의 끝)."""
    ref = t.get('ext_ref') if isinstance(t, dict) else None
    try:
        return int(str(ref).rsplit('|', 1)[1]) if ref else None
    except (IndexError, ValueError):
        return None


def rc_receive(conn, to_path, frm, inner, session_id=None):
    """다른 기기에서 받은 압축 글을 이 DB 의 일(transport rc_in)로 넣고 바로 가져감(본문은 이미 그 세션 문맥에 있다).
    같은 글(보낸 주소 · 보낸 path · 번호)은 한 번만. 반환 (task id, 새로 넣었나) — rc 머리가 아니면 (None, False)."""
    h = parse_rc_task(inner)
    if not h:
        return None, False
    ext_ref = f'{frm or "-"}|{h["from"]}|{h["id"]}'
    with conn.cursor() as c:
        c.execute('select id from mem.tasks where ext_ref = %s', (ext_ref,))
        r = c.fetchone()
        if r:
            conn.rollback()
            return r[0], False
        title = clip(one_line(redacted(h['title'])), 200) or f'task#{h["id"]}'
        nid = _task_note(conn, to_path, title, h['body'], session_id, None) if h['body'] else None
        c.execute("""insert into mem.tasks(from_path, to_path, title, note_id, priority, transport, status, ext_ref,
                                           reply_to)
                     values (%s::ltree, %s::ltree, %s, %s, 'normal', 'rc_in', 'open', %s, %s)
                     on conflict (ext_ref) where ext_ref is not null do nothing returning id""",
                  (h['from'] if _LTREE_RE.match(h['from']) else None, to_path, title, nid, ext_ref, frm))
        r = c.fetchone()
        if not r:                      # 동시에 다른 쪽이 넣음
            conn.rollback()
            c.execute('select id from mem.tasks where ext_ref = %s', (ext_ref,))
            return c.fetchone()[0], False
        tid = r[0]
        c.execute('update mem.tasks set batch_id = %s where id = %s', (tid, tid))
        t = _task_row(c, tid, lock=True)
        _claim(conn, t, session_id)
    conn.commit()
    return tid, True


def rc_receive_line(tid, ext_id, reply_to):
    """rc 일을 넣은 뒤 모델에게 보일 한 줄 — 끝나면 `task done` 과 한 줄 보고를 **한 응답에서**(보고 줄은 출력을 기다리지
    않고 만들 수 있다 — 받는 쪽 요청 하나를 아낀다). 확인 · 답장 메시지는 없다."""
    to = f' to={reply_to}' if reply_to else ''
    return (f'[memdb rc 일 task#{tid} 넣음(가져감) — 끝나면 한 응답에서 memdb task done {tid} --result "결과 한 줄" + '
            f'SendMessage{to} 「[task#{ext_id} 끝 — 결과 한 줄]」(못 하면 실패, 물을 것은 질문 · 확인 답장 없음)]')


def rc_report_only(inner):
    """메시지 안 글이 한 줄 보고만으로 된 글인가 — 빈 줄을 뺀 모든 줄이 `[task#12 끝|실패|질문 — …]` 꼴이어야 한다.
    rc 머리 글 · 보통 글 안에 인용된 보고 줄은 보고로 보지 않는다(받는 쪽 DB 의 같은 번호 일을 잘못 끝내지 않게).
    반환 매치 목록(아니면 [])."""
    lines = [ln for ln in (inner or '').replace('\r', '').split('\n') if ln.strip()]
    if not lines or parse_rc_task(inner):
        return []
    ms = [_RC_REPORT_RE.match(ln) for ln in lines]
    return ms if all(ms) else []


def rc_set_sent_to(conn, pairs):
    """보낸 쪽: rc 일을 보낸 주소(conf/transport 의 SendMessage 주소)를 reply_to 에 적는다 — 한 줄 보고는 이 주소에서
    온 것만 적는다(rc_apply_reports). pairs [(task id, 주소)] — 주소가 없으면 건너뜀(이미 적힌 것은 그대로)."""
    pairs = [(t, a) for t, a in pairs if a]
    if not pairs:
        return
    with conn.cursor() as c:
        for tid, addr in pairs:
            c.execute("""update mem.tasks set reply_to = %s where id = %s and transport = 'rc' and reply_to is null""",
                      (addr, tid))
    conn.commit()


def rc_sent_in_block(b):
    """transcript 의 assistant content 블록 하나가 rc 머리 `[task#N 보낸곳 · …]` 로 시작하는 SendMessage 면
    (task id, 머리의 보낸곳, 받는 주소), 아니면 None."""
    if not isinstance(b, dict) or b.get('type') != 'tool_use' or b.get('name') != 'SendMessage':
        return None
    inp = b.get('input') if isinstance(b.get('input'), dict) else {}
    to = inp.get('to')
    h = parse_rc_task(str(inp.get('message') or '')) if isinstance(to, str) and to else None
    return (h['id'], h['from'], to) if h else None


def rc_mark_sent(cur, sent, rules=None):
    """보낸 쪽 훅(Stop · PreCompact · SessionEnd 추출 — memdb_hook._flush_extract 가 그 트랜잭션 안에서 부름): 이 세션이
    보낸 rc 머리 SendMessage 의 받는 주소를 그 일의 reply_to 에 적는다(12-17 검토 결함 — conf/transport 에 주소가 없는
    rc 일을 보낸 세션이 /clear 되거나 transcript 가 길어져도 한 줄 보고를 맞는 주소로 가리게). sent [(task id, 보낸곳,
    주소)] — 옛것부터(같은 일을 다시 보냈으면 마지막 주소). 머리의 보낸곳이 그 일의 from_path 인 열린 rc 일만,
    받는 path 에 conf/transport 주소가 있으면 그 주소(put 때 적힘)를 그대로 둔다. commit 하지 않는다. 반환 적은 수."""
    if not sent:
        return 0
    rules = read_transport() if rules is None else rules
    n = 0
    for tid, frm, to in sent:
        cur.execute("""select to_path::text from mem.tasks
                        where id = %s and transport = 'rc' and status <> all(%s) and from_path::text = %s""",
                    (tid, list(TASK_END), frm))
        r = cur.fetchone()
        if not r:
            continue
        hit = next((a for pre, _m, a in rules if _covers(pre, r[0])), None)
        if hit:
            continue
        cur.execute("""update mem.tasks set reply_to = %s
                        where id = %s and reply_to is distinct from %s""", (to, tid, to))
        n += cur.rowcount
    return n


def transcript_rc_sent_to(conn, tids, session_id=None, scan=4 * 1024 * 1024):
    """보낸 쪽 이 세션 transcript 끝(scan 바이트)에서 rc 머리 `[task#N …]` 로 시작하는 SendMessage 의 받는 주소(to)를
    찾는다(conf/transport 에 주소가 없어 모델이 주소를 골라 보낸 rc 일). 반환 {task id: 주소} — 같은 일은 가장 최근 것.
    훅이 추출 때 적지 못한 것(아직 Stop 전 — 같은 턴 안에 보고가 온 경우)만 여기서 찾는다(rc_mark_sent)."""
    want, out = set(tids), {}
    if not want:
        return out
    data = _transcript_tail(conn, session_id, scan)
    if not data:
        return out
    for ln in reversed(data.split('\n')):
        if 'SendMessage' not in ln or '[task#' not in ln:
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        cont = (e.get('message') or {}).get('content') if isinstance(e, dict) else None
        for x in cont if isinstance(cont, list) else []:
            s = rc_sent_in_block(x)
            if s and s[0] in want and s[0] not in out:
                out[s[0]] = s[2]
        if len(out) == len(want):
            break
    return out


def rc_apply_reports(conn, inner, frm=None, session_id=None, skipped=None):
    """보낸 쪽: 한 줄 보고만으로 된 메시지(rc_report_only)의 `[task#12 끝|실패|질문 — …]` 를 이 DB 의 rc 일에 적는다
    (모델 호출 없이). 그 메시지는 이미 허브 문맥에 있으므로 알린 것으로(reported_at) 둔다. rc 가 아닌 일 · 이미 끝난 일 ·
    이미 적힌 같은 질문은 건너뛴다(같은 글을 다시 적어도 그대로 — `task put --from-message` 가 transcript 를 다시 본다).
    보낸 주소(frm)가 그 일을 보낸 곳과 같을 때만 적는다(12-17 검토 결함 — 관계없는 주소의 보고 줄이 같은 번호 일을
    끝내지 않게): 보낸 곳은 reply_to(put 때 conf/transport 주소 · 보낸 세션의 훅이 추출 때 적은 SendMessage 주소 —
    rc_mark_sent), 없으면 이 세션 transcript 의 그 일 SendMessage 주소(찾으면 reply_to 에 적음). 맞지 않아 안 적은 것은 skipped 에 (task id, 종류, 보낸 곳 또는 None) 으로 더한다.
    반환 [(task id, done|failed|question)]."""
    out = []
    for m in rc_report_only(inner):
        tid, kind, txt = int(m.group(1)), _RC_REPORT_KIND[m.group(2)], clip(one_line(redacted(m.group(3))), 300)
        with conn.cursor() as c:
            c.execute('select status, transport, question, reply_to from mem.tasks where id = %s', (tid,))
            r = c.fetchone()
        conn.rollback()
        if not r or r[1] != 'rc':
            continue
        if r[0] in TASK_END or (kind == 'question' and r[2] == txt):
            continue                   # 이미 끝남 · 같은 질문 — 다시 적지 않음(주소도 보지 않음)
        addr = r[3]
        if not addr:
            addr = transcript_rc_sent_to(conn, [tid], session_id).get(tid)
            if addr:
                rc_set_sent_to(conn, [(tid, addr)])
        if not frm or frm != addr:
            if skipped is not None:
                skipped.append((tid, kind, addr))
            continue
        with conn.cursor() as c:
            c.execute('select status, transport, question from mem.tasks where id = %s for update', (tid,))
            r = c.fetchone()
            if not r or r[1] != 'rc':
                conn.rollback()
                continue
            if kind == 'question':
                if r[0] in TASK_END or r[2] == txt:
                    conn.rollback()
                    continue
                c.execute("""update mem.tasks set question = %s, asked_at = now(), reported_at = now(),
                                    updated_at = now() where id = %s""", (txt, tid))
            elif r[0] not in TASK_END:
                c.execute("""update mem.tasks set status = %s, result = %s, finished_at = now(), reported_at = now(),
                                    updated_at = now() where id = %s""", (kind, txt or None, tid))
            else:
                conn.rollback()
                continue
        conn.commit()
        out.append((tid, kind))
    return out


def rc_skip_line(tid, kind, frm, addr):
    """주소가 맞지 않아 적지 않은 보고 한 줄(모델에게) — 맞는 보고면 손으로 적는 길."""
    how = (f'memdb task set {tid} {kind} --result "…"' if kind != 'question'
           else f'memdb task show {tid} 뒤 답')
    where = (f'≠ 그 일을 보낸 곳 {addr}' if addr
             else '· 그 일을 보낸 곳 모름(conf/transport 주소 · 훅이 적은 보낸 기록 · 이 세션의 보낸 기록 없음)')
    return clip(f'[memdb rc 보고 task#{tid} 안 적음 — 보낸 주소 {frm or "없음"} {where} · 그 일의 보고가 맞으면 {how}]',
                TASK_LINE_MAX)


def rc_inbound(conn, path, session_id=None, prompt=None):
    """훅(UserPromptSubmit) — 다른 세션 메시지 안의 rc 머리면 이 DB 의 일로 넣고 한 줄, 한 줄 보고면 보낸 일에 적기.
    반환 (모델에게 보일 글, 기록용 설명). 메시지가 아니거나 rc 글이 없으면 ('', '')."""
    prompt = prompt or ''
    if '<cross-session-message' not in prompt or '[task#' not in prompt:
        return '', ''
    lines, notes = [], []
    for frm, inner in cross_messages(prompt):
        tid, new = rc_receive(conn, path, frm, inner, session_id)
        if tid and new:
            lines.append(clip(rc_receive_line(tid, parse_rc_task(inner)['id'], frm), TASK_LINE_MAX))
            notes.append(f'rc 일 task#{tid}')
        elif tid:
            notes.append(f'rc 일 task#{tid} 이미 있음')
        if tid:
            continue                   # rc 머리 글 본문 안의 보고 꼴 줄은 보고가 아니다(받는 쪽 DB 의 같은 번호 일)
        skipped = []
        reps = rc_apply_reports(conn, inner, frm, session_id, skipped)
        if reps:
            notes.append('rc 보고 ' + ' '.join(f'task#{t}:{k}' for t, k in reps))
        if skipped:
            notes.append('rc 보고 주소 다름 ' + ' '.join(f'task#{t}' for t, _k, _a in skipped))
            lines += [rc_skip_line(t, k, frm, a) for t, k, a in skipped[:3]]
    return '\n'.join(lines), ' · '.join(notes)


def last_rc_message(conn, session_id=None, scan=4 * 1024 * 1024):
    """`task put --from-message`(표준입력 없음): 이 세션 transcript 끝에서 rc 머리가 든 가장 최근 다른 세션 메시지를
    찾는다(모델이 본문을 다시 쓰지 않게). 반환 (보낸 주소, 메시지 안 글) 또는 (None, None)."""
    for frm, inner in transcript_cross_messages(conn, session_id, scan):
        if parse_rc_task(inner):
            return frm, inner
    return None, None


def transcript_rc_reports(conn, session_id=None, scan=4 * 1024 * 1024):
    """이 세션 transcript 끝(scan 바이트)의 한 줄 보고 메시지 전부 [(보낸 주소, 글)] — 옛것부터. 훅이 없거나 훅이 돌지
    않은 메시지(일하는 중 끼어든 메시지 등)의 보고를 `task put --from-message` 로 적을 때."""
    out, seen = [], set()
    for f, i in reversed(list(transcript_cross_messages(conn, session_id, scan))):
        if (f, i) not in seen and rc_report_only(i):      # 같은 메시지가 transcript 에 두 번(대기열 · 입력) 남기도 함
            seen.add((f, i))
            out.append((f, i))
    return out


def _transcript_tail(conn, session_id=None, scan=4 * 1024 * 1024):
    """이 세션(세션 id · env · 조상 claude pid) transcript 끝 scan 바이트의 글. 없으면 None."""
    sids = [s for s in (session_id, os.environ.get('CLAUDE_SESSION_ID'), os.environ.get('MEMDB_SESSION')) if s]
    try:
        pid = find_claude_pid(depth=5)
    except Exception:
        pid = None
    with conn.cursor() as c:
        c.execute("""select transcript from mem.sessions
                      where transcript is not null and (session_id = any(%s) or claude_pid = %s)
                      order by (session_id = any(%s)) desc, coalesce(last_event_at, last_seen_at, started_at) desc
                      limit 1""", (sids, pid or -1, sids))
        r = c.fetchone()
    conn.rollback()
    if not r or not r[0] or not os.path.exists(r[0]):
        return None
    try:
        with open(r[0], 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(size - scan, 0))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return None


def transcript_cross_messages(conn, session_id=None, scan=4 * 1024 * 1024):
    """이 세션 transcript 끝(scan 바이트)의 `[task#` 가 든 다른 세션 메시지 (보낸 주소, 메시지 안 글) — 최근 것부터."""
    data = _transcript_tail(conn, session_id, scan)
    if not data:
        return
    for ln in reversed(data.split('\n')):
        if 'cross-session-message' not in ln or '[task#' not in ln:
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        cont = (e.get('message') or {}).get('content') if isinstance(e, dict) else None
        if cont is None and isinstance(e, dict):
            cont = e.get('content')
        if isinstance(cont, list):
            cont = '\n'.join(x.get('text', '') for x in cont if isinstance(x, dict))
        if not isinstance(cont, str):
            continue
        yield from reversed(cross_messages(cont))


# ---- 0.8.1 배달원(dispatcher, 13절 2-2 · 5) — 공통 조각(배달원 본체는 lib/memdb_dispatch.py)

def is_dispatch_wake(prompt):
    """배달원이 방에 넣은 입력 `[memdb 일 N건 — task#12 …]` 인가(허브에 넣는 `[memdb 일 끝 …]` 은 아님)."""
    s = (prompt or '').lstrip()
    return s.startswith('[memdb 일 ') and not s.startswith('[memdb 일 끝')


def read_wake_targets(fp=None):
    """conf/wake_targets(설정 MEMDB_WAKE_TARGETS): 줄마다 `path 깨울곳`(깨울곳은 MEMDB_WAKE_CMD 의 {target},
    공백이 있으면 그대로 이어 붙인 나머지), # 주석. 반환 {path: target}."""
    out = {}
    for s in _conf_lines(fp or cfg.get('MEMDB_WAKE_TARGETS') or WAKE_TARGETS_FILE):
        parts = s.split(None, 1)
        if len(parts) == 2 and _LTREE_RE.match(parts[0]):
            out[parts[0]] = parts[1].strip()
    return out


_HB_FIELD_RE = re.compile(r'(?:^|\s)(\w+)=(\S*)')


def dispatch_hb_key(scope=None):
    """배달원 박동 키 — 범위마다 따로(같은 범위는 잠금으로 하나만 돈다). 여럿이 돌아도 서로 덮어쓰지 않는다."""
    return f'{DISPATCH_HB_KEY}:{scope or "*"}'


def dispatch_hb_value(pid, scope, wake_on, targets, once=False):
    """박동 값: `pid=… scope=… wake=on|off targets=N mode=serve|once paths=a,b` — paths 는 이 배달원이 실제로 깨울 수
    있는 path(깨울곳이 있고 범위 안). put 출력이 이것으로 「배달원이 깨움」을 정한다(dispatch_wakeable)."""
    paths = sorted(p for p in (targets or {}) if not scope or _covers(scope, p)) if wake_on else []
    return (f'pid={pid} scope={scope or "전체"} wake={"on" if wake_on else "off"} targets={len(targets or {})} '
            f'mode={"once" if once else "serve"} paths={",".join(paths)}')


def _hb_rows(conn):
    """박동 행 [(키, 값, 시각)] — 범위별 키와 예전(0.8.1 첫 구현) 한 키."""
    with conn.cursor() as c:
        c.execute("""select key, value, updated_at from mem.meta where key = %s or key like %s
                      order by updated_at desc nulls last""", (DISPATCH_HB_KEY, DISPATCH_HB_KEY + ':%'))
        rows = c.fetchall()
    conn.rollback()
    return rows


def dispatch_wakeable(conn, max_age=DISPATCH_ALIVE_S):
    """지금 상주 배달원이 깨울 수 있는 path 집합. 박동이 max_age 초 안이고 wake=on · mode=serve 인 배달원의
    paths(깨울곳 있음 · 범위 안)만 — 명령 틀 없이 뜬 배달원 · --once · 다른 범위 · 다른 깨울곳 파일로는 「배달원이
    깨움」이 되지 않는다(허브가 신호를 빼먹지 않게)."""
    now = _dt.datetime.now(_dt.timezone.utc)
    out = set()
    for _k, v, at in _hb_rows(conn):
        if not at or (now - at).total_seconds() > max_age:
            continue
        f = dict(_HB_FIELD_RE.findall(v or ''))
        if f.get('wake') != 'on' or f.get('mode') != 'serve':
            continue
        out.update(p for p in (f.get('paths') or '').split(',') if p)
    return out


def dispatch_alive(conn, path=None, max_age=DISPATCH_ALIVE_S):
    """상주 배달원이 살아 있고(path 를 주면) 그 path 를 깨울 수 있나."""
    w = dispatch_wakeable(conn, max_age)
    return (path in w) if path else bool(w)


def dispatch_health(conn):
    """memdb health 한 줄(13절 5): 배달원(범위마다) 마지막 박동 · 안 배달된 일 수 · 가장 오래 기다린 일."""
    hbs = _hb_rows(conn)
    with conn.cursor() as c:
        c.execute("""select count(*), min(created_at), (array_agg(id order by created_at))[1]
                       from mem.tasks where status = 'open' and transport = 'db' and delivered_at is null""")
        n, oldest, oid = c.fetchone()
    conn.rollback()
    now = _dt.datetime.now(_dt.timezone.utc)
    parts = []
    for _k, v, at in hbs[:4]:
        if not at:
            continue
        age = int((now - at).total_seconds())
        shown = re.sub(r'\s*paths=\S*', '', v or '')
        parts.append(f'마지막 박동 {at.astimezone():%m-%d %H:%M:%S}({age}초 전'
                     + (' — 멈춤?' if age > DISPATCH_ALIVE_S else '') + f') {clip(one_line(shown), 60)}')
    if parts:
        hb = '배달원: ' + ' / '.join(parts)
    else:
        hb = '배달원: 기록 없음(상주 없는 기기 — 허브가 신호 메시지)'
    if n:
        mins = int((now - oldest).total_seconds() // 60)
        hb += f' · 안 배달된 일 {n}건 · 가장 오래 기다린 task#{oid} {mins}분'
    else:
        hb += ' · 안 배달된 일 0건'
    return hb


# ---- 받는 세션 고르기 (memdb who)

def _proc_comm(pid):
    try:
        with open(f'/proc/{int(pid)}/comm') as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def find_claude_pid(start=None, depth=3):
    """훅의 조상 가운데 claude 프로세스 pid(바로 위, 또는 셸 하나를 건너 그 위). 없으면 None.
    시험 · 다른 프로그램이 훅을 부를 때(조상이 셸 · claude 가 아님) 엉뚱한 claude 를 잡지 않게 셸만 건넌다."""
    env = os.environ.get('MEMDB_CLAUDE_PID')
    if env is not None:                     # 시험용: '0' 이면 찾지 않음
        return int(env) if env.isdigit() and int(env) > 0 else None
    pid = start or os.getppid()
    for _ in range(depth):
        comm = _proc_comm(pid)
        if comm is None:
            return None
        if comm == 'claude' or os.path.exists(os.path.join(CC_SOCKS, f'{pid}.sock')):
            return pid
        if comm not in ('sh', 'bash', 'dash', 'zsh'):
            return None
        try:
            with open(f'/proc/{pid}/stat') as f:
                st = f.read()
            pid = int(st[st.rindex(')') + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            return None
    return None


def peer_addr_for(pid):
    """claude pid → 내장 SendMessage 주소(소켓이 있을 때만)."""
    if not pid:
        return None
    sock = os.path.join(CC_SOCKS, f'{pid}.sock')
    return f'uds:{sock}' if os.path.exists(sock) else None


def who_rows(conn, path, hours=WHO_HOURS):
    """그 path(처음 연 폴더 기준 — sessions.path 는 처음 값을 지킨다)의 세션. 반환 [dict] — 살아 있는 것 먼저.
    alive: True(claude 프로세스가 살아 있고 그 pid 의 가장 최근 세션) · False(끝남) · None(pid 를 모름 — 끝남 기록이 없음)
    state: 쉼(마지막 턴 이벤트 Stop · SessionStart) · 일함(UserPromptSubmit 뒤 Stop 없음) · 일함?(그게 30분 넘음) · 모름"""
    with conn.cursor() as c:
        c.execute("""select session_id, started_at, last_seen_at, last_event, last_event_at, claude_pid, peer_addr,
                            ended_at, cwd
                       from mem.sessions
                      where path = %s::ltree
                        and coalesce(last_event_at, last_seen_at, started_at) >= now() - make_interval(hours => %s)
                      order by coalesce(last_event_at, last_seen_at, started_at) desc limit 30""", (path, hours))
        rows = c.fetchall()
        pids = sorted({r[5] for r in rows if r[5]})
        latest = {}
        if pids:      # 같은 claude 프로세스가 /clear 로 세션을 바꾸면 옛 세션은 끝난 것
            c.execute("""select distinct on (claude_pid) claude_pid, session_id from mem.sessions
                          where claude_pid = any(%s)
                          order by claude_pid, coalesce(last_event_at, last_seen_at, started_at) desc""", (pids,))
            latest = dict(c.fetchall())
    conn.rollback()
    now = _dt.datetime.now(_dt.timezone.utc)
    out = []
    for sid, started, seen, ev, ev_at, pid, addr, ended, cwd in rows:
        last = ev_at or seen or started
        closed = ended is not None and (last is None or ended >= last - _dt.timedelta(seconds=5))
        if pid:
            alive = (not closed and _proc_comm(pid) == 'claude' and latest.get(pid) == sid)
        else:
            alive = False if closed else None
        if ev == 'UserPromptSubmit':
            st = '일함?' if ev_at and (now - ev_at).total_seconds() > WHO_BUSY_STALE_MIN * 60 else '일함'
        elif ev in ('Stop', 'SessionStart'):
            st = '쉼'
        else:
            st = '모름'
        if alive is True and not addr:
            addr = peer_addr_for(pid)
        out.append({'session_id': sid, 'last': last, 'event': ev, 'state': st, 'alive': alive,
                    'pid': pid, 'addr': addr if alive is not False else None, 'cwd': cwd})
    out.sort(key=lambda d: ({True: 0, None: 1, False: 2}[d['alive']], -(d['last'].timestamp() if d['last'] else 0)))
    return out


def who_lines(conn, path, hours=WHO_HOURS, show=5):
    rows = who_rows(conn, path, hours)
    live = [d for d in rows if d['alive'] is not False]
    gone = len(rows) - len(live)
    head = f'[who {path} — 살아 있음 {sum(1 for d in rows if d["alive"])} · 모름 {sum(1 for d in rows if d["alive"] is None)}' \
           f' · 끝남 {gone} ({hours}시간)]'
    out = [head]
    for d in live[:show]:
        alive = '' if d['alive'] else ' (살아 있는지 모름 — pid 기록 없음)'
        to = f' · SendMessage to={d["addr"]}' if d['addr'] else ''
        out.append(clip(f'{d["session_id"][:8]} {d["state"]} {d["last"]:%m-%d %H:%M}{to}{alive}', LINE_MAX))
    if len(live) > show:
        out.append(f'… {len(live) - show}개 더')
    if not live:
        out.append('(열린 세션 없음 — 일은 쌓아 두면 세션을 열 때 상태 「받은 일」에 보임)')
    return out


def wake_hint(conn, tid, path, rows=None):
    """task put 출력 한 줄(db 대상은 신호 한 줄). 몰입 중(일함)이면 깨우지 않는다(13절 2-3)."""
    rows = who_rows(conn, path) if rows is None else rows
    live = [d for d in rows if d['alive']]
    maybe = [d for d in rows if d['alive'] is None]
    more = lambda k: f' 외 {k}' if k > 0 else ''   # noqa: E731
    if live:
        idle = [d for d in live if d['state'] == '쉼']
        if idle and idle[0]['addr']:
            d = idle[0]
            return clip(f'task#{tid} → {path} · 쉼 · 깨울 때만 SendMessage to={d["addr"]} 「task#{tid}」'
                        f'{more(len(live) - 1)}', LINE_MAX)
        d = live[0]
        if d['state'] in ('일함', '일함?'):
            return f'task#{tid} → {path} · 일하는 중 — 깨우지 않음(다음 입력에 붙음){more(len(live) - 1)}'
        return f'task#{tid} → {path} · {d["state"]}(주소 모름) — 다음 입력에 붙음{more(len(live) - 1)}'
    if maybe:
        return f'task#{tid} → {path} · 세션 있음(살았는지 모름) — 다음 입력에 붙음'
    return f'task#{tid} → {path} · 열린 세션 없음 — 열면 상태 「받은 일」에 보임'


# ---- 받는 쪽: take · done · fail · ask

def _task_row(c, tid, lock=False):
    c.execute("""select id, from_path::text, to_path::text, title, note_id, status, urgent, created_at, taken_at,
                        taken_session, result, question, asked_at, todo_id, finished_at, from_session,
                        priority, transport, ext_ref, reply_to, batch_id
                   from mem.tasks where id = %s""" + (' for update' if lock else ''), (tid,))
    r = c.fetchone()
    if not r:
        raise MemdbError(f'task#{tid} 없음')
    keys = ('id', 'from_path', 'to_path', 'title', 'note_id', 'status', 'urgent', 'created_at', 'taken_at',
            'taken_session', 'result', 'question', 'asked_at', 'todo_id', 'finished_at', 'from_session',
            'priority', 'transport', 'ext_ref', 'reply_to', 'batch_id')
    return dict(zip(keys, r))


def task_todo_title(t):
    return clip(f'task#{t["id"]} 진행 중({t["from_path"] or "?"} 지시) — {one_line(t["title"])}', 200)


def _claim(conn, t, session_id):
    """open 이면 taken 으로 + 받는 path 의 열린 할 일 「task#N 진행 중(…지시) — 제목」(13절 2-3: 두 곳에서 같은 일을
    하지 않게). commit 하지 않는다. 반환 새로 가져갔나."""
    if t['status'] != 'open':
        return False
    tid, _new = add_item(conn, t['to_path'], 'todo', task_todo_title(t),
                         body=f'task#{t["id"]} 본문: memdb task take {t["id"]}'
                              + (f' (note#{t["note_id"]})' if t['note_id'] else ''),
                         session_id=session_id, source=f'task#{t["id"]}',
                         hash_=item_hash('memdb-task-todo', t['id']), commit=False)
    with conn.cursor() as c:
        c.execute("""update mem.tasks set status = 'taken', taken_at = now(), taken_session = %s, todo_id = %s,
                            delivered_at = coalesce(delivered_at, now()),
                            delivered_session = coalesce(delivered_session, %s), updated_at = now()
                      where id = %s and status = 'open'""", (session_id, tid, session_id, t['id']))
        ok = c.rowcount > 0
    if ok:
        t.update(status='taken', todo_id=tid, taken_session=session_id)
    return ok


def _note_body(c, nid):
    if not nid:
        return ''
    c.execute('select body from mem.notes where id = %s', (nid,))
    r = c.fetchone()
    return r[0] if r else ''


def task_take(conn, tid, session_id=None, start=0, max_chars=TASK_BODY_MAX):
    """일 읽기 + 가져가기(open 이면 taken). 본문은 start 부터 max_chars 자. 반환 글."""
    with conn.cursor() as c:
        t = _task_row(c, tid, lock=True)
        before = t['status']
        claimed = _claim(conn, t, session_id)
        body = _note_body(c, t['note_id'])
    conn.commit()
    urg = ' [긴급]' if t['urgent'] else ''
    st = t['status'] + (' (지금 가져감)' if claimed else '')
    head = clip(f'task#{t["id"]} {st}{urg} · from {t["from_path"]} {t["created_at"]:%m-%d %H:%M} · '
                f'{one_line(t["title"])}', LINE_MAX)
    out = [head]
    if before == 'taken' and t['taken_session'] and t['taken_session'] != session_id:
        out.append(f'(이미 다른 세션이 가져감: {t["taken_session"][:8]} {t["taken_at"]:%m-%d %H:%M})')
    if before in TASK_END:
        out.append(f'(이미 끝남: {before}' + (f' → {one_line(t["result"])}' if t['result'] else '') + ')')
    if body:
        seg = body[start:start + max_chars]
        out += ['---', seg.rstrip()]
        end = start + len(seg)
        if end < len(body):
            out.append(f'… (남음 {len(body) - end}자: memdb task take {t["id"]} --from {end})')
    else:
        out.append('(본문 없음 — 제목이 전부)')
    if t['status'] == 'taken':
        out.append(f'끝나면: memdb task done {t["id"]} --result "한 줄" (답장 메시지는 보내지 않는다)')
    return '\n'.join(out)


def task_finish(conn, tid, status, result=None, session_id=None):
    """done · failed · cancelled. 결과가 길거나 여러 줄이면 note 로 두고 첫 줄 + note 번호만 result 에.
    받는 path 의 진행 중 할 일은 done(실패 · 거둠은 invalid)으로. 보낸 쪽에 알릴 것으로(reported_at 비움 — 거둠은 제외).
    반환 (task dict, result 글)."""
    if status not in TASK_END:
        raise MemdbError(f'끝 상태 오류: {status} ({" · ".join(TASK_END)})')
    res = redacted(result.strip()) if result and result.strip() else None
    with conn.cursor() as c:
        t = _task_row(c, tid, lock=True)
        if t['status'] in TASK_END:
            conn.rollback()
            raise MemdbError(f'task#{tid} 이미 {t["status"]}')
        if res and (len(res) > TASK_RESULT_INLINE or '\n' in res):
            nid = note_put(conn, t['to_path'], f'task#{tid} 결과', res, session_id=session_id, commit=False)
            res = clip(one_line(res.split('\n', 1)[0]), 200) + f' (note#{nid})'
        if status != 'cancelled' and t['status'] == 'open':
            _claim(conn, t, session_id)        # 가져가지 않고 바로 끝낸 일도 할 일 기록을 남긴다
        # 거둠 · rc_in(보고는 받는 쪽이 한 줄 메시지로 — 이 DB 의 보낸 path 훅 한 줄은 내지 않음)은 알린 것으로
        c.execute("""update mem.tasks set status = %s, result = coalesce(%s, result), finished_at = now(),
                            updated_at = now(),
                            reported_at = case when %s = 'cancelled' or transport = 'rc_in' then now() end
                      where id = %s""", (status, res, status, tid))
        if t['todo_id']:
            tail = f'결과({_dt.date.today():%m-%d}, {status}): {res}' if res else f'{status}({_dt.date.today():%m-%d})'
            c.execute("""update mem.items set status = %s, updated_at = now(),
                                body = case when coalesce(body, '') = '' then %s else body || E'\\n\\n' || %s end
                          where id = %s and status = 'open'""",
                      ('done' if status == 'done' else 'invalid', tail, tail, t['todo_id']))
    conn.commit()
    t['status'] = status
    return t, res


def task_ask(conn, tid, question, session_id=None):
    """받는 쪽 질문(결정 필요). 보낸 path 의 다음 입력에 훅이 한 줄로 붙인다. 반환 (task dict, 보낸 세션 주소 또는 None)."""
    q = clip(one_line(redacted(question or '')), 500)
    if not q:
        raise MemdbError('질문이 비었음')
    with conn.cursor() as c:
        t = _task_row(c, tid, lock=True)
        c.execute("""update mem.tasks set question = %s, asked_at = now(), updated_at = now(),
                            reported_at = case when transport = 'rc_in' then now() end
                      where id = %s""", (q, tid))
        addr = None
        if t['from_session']:
            c.execute('select claude_pid, peer_addr from mem.sessions where session_id = %s', (t['from_session'],))
            r = c.fetchone()
            if r and r[0] and _proc_comm(r[0]) == 'claude':
                addr = r[1] or peer_addr_for(r[0])
    conn.commit()
    return t, addr


# ---- 보낸 쪽: show · list

def _task_line(r, width=LINE_MAX):
    """(id, created_at, status, urgent, from, to, title, note_id, result, taken_session, taken_at, question,
    asked_at, finished_at) → 한 줄."""
    urg = ('[긴급] ' if r[3] else '') + _task_tags(r)
    st, when = r[2], f'{r[1]:%m-%d}'
    if st == 'taken' and r[9] and r[10]:
        st += f'({r[9][:8]} {r[10]:%H:%M})'
    elif st in TASK_END and r[13]:
        when = f'{r[13]:%m-%d %H:%M}'          # 끝난 일은 끝난 때
    note = f' (note#{r[7]})' if r[7] else ''
    res = f' → {one_line(r[8])}' if r[8] else ''
    q = f' · 질문: {one_line(r[11])}' if r[11] and r[2] not in TASK_END else ''
    return clip(f'task#{r[0]} {when} {st} {urg}{r[4]}→{r[5]}  {one_line(r[6])}{note}{res}{q}', width)


_TASK_COLS = """id, created_at, status, urgent, from_path::text, to_path::text, title, note_id, result, taken_session,
                taken_at, question, asked_at, finished_at, transport, priority"""


def _task_tags(r):
    """_TASK_COLS 행의 덧붙임 표시(0.8.1): [rc] · [rc_in] · [low]. 없으면 ''."""
    out = ''
    if len(r) > 15:
        if r[14] and r[14] != 'db':
            out += f'[{r[14]}] '
        if r[15] == 'low':
            out += '[low] '
    return out


def _sent_line(r):
    """상태 「보낸 일」 한 줄: `- task#12 → 받는곳 상태  제목 → 결과`(받은 일 줄 「… from …」과 꼴이 다르다)."""
    tid, _cr, st, urg, _frm, to, title, _note, res, tsess, tat, q, _aat, fin = r[:14]
    if st == 'taken' and tsess and tat:
        s = f'taken({tsess[:8]} {tat:%H:%M})'
    elif st in TASK_END and fin:
        s = f'{st} {fin:%m-%d %H:%M}'
    else:
        s = st
    tail = f' → {one_line(res)}' if res else ''
    ask = f' · 질문: {one_line(q)}' if q and st not in TASK_END else ''
    tags = _task_tags(r).rstrip()
    return clip(f'- task#{tid} → {to} {s}{" [긴급]" if urg else ""}{" " + tags if tags else ""}  '
                f'{one_line(title)}{tail}{ask}', LINE_MAX)


def task_show(conn, ids, mark_reported=True):
    """보낸 쪽이 결과를 한 번에(여러 id). 끝남 · 질문을 본 것으로(reported_at) 적는다."""
    with conn.cursor() as c:
        c.execute(f'select {_TASK_COLS} from mem.tasks where id = any(%s) order by id', (list(ids),))
        rows = c.fetchall()
        found = {r[0] for r in rows}
        if mark_reported and rows:
            c.execute("""update mem.tasks set reported_at = now()
                          where id = any(%s) and reported_at is null
                            and (status = any(%s) or asked_at is not null)""", (list(found), list(TASK_END)))
    conn.commit()
    out = [_task_line(r) for r in rows]
    miss = [i for i in ids if i not in found]
    if miss:
        out.append('없음: ' + ' '.join(f'task#{i}' for i in miss))
    return out


def task_list(conn, path, to=None, open_only=False, limit=30, status=None, frm=None):
    where, params = [], []
    if to:
        where.append('to_path = %s::ltree')
        params.append(to)
    if frm:
        where.append('from_path = %s::ltree')
        params.append(frm)
    if not to and not frm:
        where.append('(to_path = %s::ltree or from_path = %s::ltree)')
        params += [path, path]
    sts = split_paths(status) if status else (list(TASK_OPEN) if open_only else None)
    if sts:
        bad = [s for s in sts if s not in TASK_STATUSES]
        if bad:
            raise MemdbError(f'task status 오류: {",".join(bad)} ({" · ".join(TASK_STATUSES)})')
        where.append('status = any(%s)')
        params.append(sts)
    with conn.cursor() as c:
        c.execute(f'select {_TASK_COLS} from mem.tasks where ' + ' and '.join(where) + ' order by id desc limit %s',
                  params + [limit])
        rows = c.fetchall()
    conn.rollback()
    return [_task_line(r) for r in rows]


def task_set(conn, tid, status, result=None):
    """상태 바로 바꾸기(예전 꼴). 끝 상태는 task_finish 로(할 일 정리 · 알림)."""
    if status not in TASK_STATUSES:
        raise MemdbError(f'task status 오류: {status} ({" · ".join(TASK_STATUSES)})')
    if status in TASK_END:
        task_finish(conn, tid, status, result)
        return
    with conn.cursor() as c:
        c.execute("""update mem.tasks set status = %s, result = coalesce(%s, result), updated_at = now()
                     where id = %s returning id""", (status, redacted(result), tid))
        if not c.fetchone():
            conn.rollback()
            raise MemdbError(f'task#{tid} 없음')
    conn.commit()


# ---- 훅(UserPromptSubmit)이 붙이는 글

def _fit_line(head, parts, tail, max_chars):
    """head + ' · '.join(parts 앞에서부터 들어가는 만큼) + tail ≤ max_chars. 반환 (글, 넣은 수)."""
    used = []
    for p in parts:
        cand = head + ' · '.join(used + [p]) + tail
        if len(cand) > max_chars:
            break
        used.append(p)
    if not used and parts:
        room = max_chars - len(head) - len(tail)
        used = [clip(parts[0], max(room, 10))]
    return (head + ' · '.join(used) + tail)[:max_chars], len(used)


def task_inbound(conn, path, session_id=None, prompt=None, wake_body=TASK_WAKE_BODY, line_max=TASK_LINE_MAX):
    """받는 path 의 새 일. 반환 (글, 붙인 id 목록, 가져간 id 목록).

    - 입력이 다른 세션 메시지(<cross-session-message)이고 `task#N`(또는 「memdb 일」) 신호면: 그 일(일반 신호는 아직 안
      붙인 일 전부)의 본문을 wake_body 자 안에서 바로 붙이고 가져감 처리(take 요청 한 번을 아낀다 — 13절 비용 모형).
      배달원(0.8.1)이 넣은 입력 `[memdb 일 N건 — task#12 task#13]` 도 같은 신호로 본다
    - 그 밖의 아직 안 붙인 일은 한 줄 `[memdb 일 N건 — task#12 제목 · …]`(≤ line_max)
    붙인 일은 delivered_at 을 적어 다시 붙이지 않는다(같은 일 반복 없음). commit 한다."""
    prompt = prompt or ''
    woke = '<cross-session-message' in prompt or is_dispatch_wake(prompt)
    src = prompt
    if woke and '[task#' in prompt:     # 0.8.1: rc 글 · 한 줄 보고 안의 task#N 은 다른 DB 의 번호 — 신호로 보지 않는다
        src = _XS_RE.sub(lambda m: '' if (parse_rc_task(m.group(2)) or _RC_REPORT_RE.search(m.group(2)))
                         else m.group(0), prompt)
    wanted = [int(x) for x in _TASK_REF_RE.findall(src)] if woke else []
    generic = woke and not wanted and bool(_WAKE_GENERIC_RE.search(src))
    with conn.cursor() as c:
        c.execute("""select id from mem.tasks
                      where to_path = %s::ltree and status = 'open' and transport = 'db'
                        and (delivered_at is null or id = any(%s))
                      order by urgent desc, id limit 20 for update skip locked""", (path, wanted))
        ids = [r[0] for r in c.fetchall()]
        if not ids:
            conn.rollback()
            return '', [], []
        rows = {i: _task_row(c, i) for i in ids}
        wake_ids = [i for i in ids if i in wanted] if wanted else (list(ids) if generic else [])
        parts, taken, room = [], [], wake_body
        for i in wake_ids:
            t = rows[i]
            body = _note_body(c, t['note_id'])
            head = (f'[memdb 일 task#{i} — from {t["from_path"]} · {one_line(t["title"])} '
                    f'(가져감 · 끝나면 memdb task done {i} --result "한 줄", 답장 없음)]')
            if room <= 0 and taken:
                break
            seg = body[:max(room, 0)]
            tail = f'\n… (남음 {len(body) - len(seg)}자: memdb task take {i} --from {len(seg)})' if len(seg) < len(body) else ''
            parts.append(head + ('\n' + seg if seg else '') + tail)
            room -= len(seg)
            _claim(conn, t, session_id)
            taken.append(i)
        rest = [i for i in ids if i not in taken]
        delivered = list(taken)
        if rest:
            items = [f'task#{i}{" [긴급]" if rows[i]["urgent"] else ""} {one_line(rows[i]["title"])}' for i in rest]
            head = f'[memdb 일 {len(rest)}건 — '
            line, n = _fit_line(head, items, ' → memdb task take ID]', line_max)
            if n < len(items):          # 다 못 넣으면 「… 외 K」 — 못 넣은 일은 붙인 것으로 치지 않는다(다음 입력에 다시)
                line, n = _fit_line(head, items, f' … 외 {len(items) - 1} → memdb task take ID · memdb task list --open]',
                                    line_max)
                line = re.sub(r' … 외 \d+ → ', f' … 외 {len(items) - n} → ', line, count=1)
            parts.append(line)
            delivered += rest[:n]
        c.execute("""update mem.tasks set delivered_at = coalesce(delivered_at, now()),
                            delivered_session = coalesce(delivered_session, %s)
                      where id = any(%s)""", (session_id, delivered))
    conn.commit()
    return '\n'.join(parts), delivered, taken


def task_outbound(conn, path, line_max=TASK_LINE_MAX):
    """보낸 path 에: 끝난(done · failed) 일 · 질문을 한 줄 `[memdb 일 끝 N건 — task#12 done: 결과 · task#13 질문: …]`.
    0.8.1: 배달원이 적은 「urgent 인데 받는 방이 몰입 중이라 대기」(waited_at)도 `task#12 대기(몰입 중)` 로 함께.
    알린 것은 reported_at(대기는 wait_reported_at)을 적는다. 반환 (글, 알린 id 목록). commit 한다."""
    with conn.cursor() as c:
        rows = _hub_rows(c, [path])
        if not rows:
            conn.rollback()
            return '', []
        line, n = hub_report_line(rows, line_max)
        _mark_hub_reported(c, rows[:n])
    conn.commit()
    return line, [r[0] for r in rows[:n]]


_HUB_COLS = """id, status, result, question, title, from_path::text, batch_id, finished_at, asked_at,
               (reported_at is null and (status in ('done', 'failed') or asked_at is not null)) as rep,
               (waited_at is not null and wait_reported_at is null and status in ('open', 'taken')) as wait"""


def _hub_rows(c, paths, lock=True):
    """보낸 path(허브)들에 알릴 것: 안 알린 끝남(done · failed) · 질문 · 대기. 실패 · 질문 · 대기 먼저. rc_in 은 뺀다(보고는
    메시지 한 줄). 행 = _HUB_COLS."""
    c.execute(f"""select {_HUB_COLS} from mem.tasks
                   where from_path = any(%s::ltree[]) and transport <> 'rc_in'
                     and ((reported_at is null and (status in ('done', 'failed') or asked_at is not null))
                          or (waited_at is not null and wait_reported_at is null and status in ('open', 'taken')))
                   order by (status = 'failed' or (asked_at is not null and status not in ('done', 'failed'))
                             or (waited_at is not null and status in ('open', 'taken'))) desc,
                            id limit 20""" + (' for update skip locked' if lock else ''), (list(paths),))
    return c.fetchall()


def _hub_item(r):
    i, st, res, q, title = r[:5]
    if r[9] and st in ('done', 'failed'):
        return f'task#{i} {st}: {one_line(res) if res else one_line(title)}'
    if r[9]:
        return f'task#{i} 질문: {one_line(q)}'
    return f'task#{i} 대기(받는 곳 몰입 중 — urgent 라도 깨우지 않음)'


def hub_report_line(rows, line_max=TASK_LINE_MAX):
    """`[memdb 일 끝 N건 — task#12 done: 결과 · task#13 질문: … · task#14 대기(…)] (자세히: …)` ≤ line_max.
    반환 (글, 넣은 앞 행 수)."""
    items = [_hub_item(r) for r in rows]
    return _fit_line(f'[memdb 일 끝 {len(rows)}건 — ', items, ' (자세히: memdb task show ID)]', line_max)


def _mark_hub_reported(c, rows):
    rep = [r[0] for r in rows if r[9]]
    wait = [r[0] for r in rows if r[10]]
    if rep:
        c.execute('update mem.tasks set reported_at = now() where id = any(%s)', (rep,))
    if wait:
        c.execute('update mem.tasks set wait_reported_at = now() where id = any(%s)', (wait,))


def state_task_ids(text):
    """state 글에서 「받은 일」(from) · 「보낸 일」(→) 줄의 task id. 훅이 SessionStart 주입 뒤 delivered · reported 를 적는다."""
    recv, sent = [], []
    sec = None
    for ln in (text or '').split('\n'):
        if ln.startswith('## '):
            sec = 'recv' if ln.startswith('## 받은 일') else ('sent' if ln.startswith('## 보낸 일') else None)
            continue
        m = re.match(r'- task#(\d+) ', ln)
        if m and sec:
            (recv if sec == 'recv' else sent).append(int(m.group(1)))
    return recv, sent


def mark_tasks_seen(conn, recv=(), sent=(), session_id=None):
    """SessionStart 상태 주입에 보인 일: 받은 일은 delivered, 보낸 일 중 끝남 · 질문은 reported."""
    with conn.cursor() as c:
        if recv:
            c.execute("""update mem.tasks set delivered_at = coalesce(delivered_at, now()),
                                delivered_session = coalesce(delivered_session, %s)
                          where id = any(%s) and status = 'open'""", (session_id, list(recv)))
        if sent:
            c.execute("""update mem.tasks set reported_at = now()
                          where id = any(%s) and reported_at is null
                            and (status in ('done', 'failed') or asked_at is not null)""", (list(sent),))
    conn.commit()


# ---------------------------------------------------------------- inbox

def inbox_put(conn, to_path, body=None, from_path=None, note_id=None):
    if not body and not note_id:
        raise MemdbError('body 또는 note 가 필요함')
    with conn.cursor() as c:
        c.execute("""insert into mem.inbox(to_path, from_path, body, note_id)
                     values (%s::ltree, %s::ltree, %s, %s) returning id""",
                  (to_path, from_path, redacted(body), note_id))
        iid = c.fetchone()[0]
    conn.commit()
    return iid


INBOX_MAX = 2000


def inbox_take(conn, path, session_id=None, max_chars=INBOX_MAX):
    """그 path 로 온 안 꺼낸 알림을 꺼내며 delivered 표시. 글로 돌려준다(없으면 '').

    한 번 출력은 max_chars 자 이하. 넘는 건은 꺼내지 않고 남겨 두며 끝에 「… N건 더」.
    첫 건이 혼자서도 넘으면 그 건만 잘라서 꺼낸다(남은 것이 영영 막히지 않게).
    """
    with conn.cursor() as c:
        c.execute("""select id, from_path, body, note_id, created_at from mem.inbox
                     where to_path = %s::ltree and delivered_at is null
                     order by id for update skip locked""", (path,))
        rows = c.fetchall()
        if not rows:
            conn.rollback()
            return ''
        lines = []
        for r in rows:
            note = f' (note#{r[3]}: memdb note get {r[3]})' if r[3] else ''
            lines.append(f'- inbox#{r[0]} {r[4]:%m-%d %H:%M} from {r[1] or "?"}: {one_line(r[2])}{note}')

        def head(n):
            return f'[memdb 알림 {n}건 — {path}]'

        def more(n):
            return f'… {n}건 더 (다음 입력 때 또는 memdb inbox take)'

        take = 0
        for k in range(1, len(rows) + 1):
            rest = len(rows) - k
            size = len(head(k)) + sum(len(x) + 1 for x in lines[:k]) + (len(more(rest)) + 1 if rest else 0)
            if size > max_chars:
                break
            take = k
        if take == 0:
            take = 1
            rest = len(rows) - 1
            room = max_chars - len(head(1)) - 1 - (len(more(rest)) + 1 if rest else 0)
            lines[0] = clip(lines[0], room)
        rest = len(rows) - take
        ids = [r[0] for r in rows[:take]]
        c.execute("""update mem.inbox set delivered_at = now(), delivered_session = %s
                     where id = any(%s)""", (session_id, ids))
    conn.commit()
    out = [head(take)] + lines[:take]
    if rest:
        out.append(more(rest))
    return '\n'.join(out)


# ---------------------------------------------------------------- 토픽(트랙) 사전 (8절)

# 8절 3: 사전 씨앗은 설정 MEMDB_TOPICS_FILE(기본 $MEMDB_HOME/conf/topics.json)에서 읽는다 — 패키지는 빈 사전으로 시작한다.
# 꼴: {"ws": [["docs", ["문서"]], ["tools", ["도구"]]], "ws.proj": [["arch", ["아키텍처", "설계"]]]}
# (path → [이름, [별칭 …]] 목록). 예시: conf/topics.json.example. description 은 그 path 의
# claude-sessions/HISTORY_<이름>.md 첫 제목 줄(있으면)
TOPIC_SEED = {}
TOPICS_FILE = cfg.get('MEMDB_TOPICS_FILE')


def load_topic_seed(fp=None):
    """씨앗 파일 → {path: [(이름, [별칭])]}. 파일이 없으면 None, 꼴이 틀리면 MemdbError."""
    fp = fp or TOPICS_FILE
    try:
        with open(fp, encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise MemdbError(f'토픽 씨앗 파일 오류: {fp}: {_first_line(e)}')
    if not isinstance(data, dict):
        raise MemdbError(f'토픽 씨앗 파일 꼴 오류: {fp} (path → [[이름, [별칭]], …])')
    out = {}
    for path, items in data.items():
        if path.startswith('_'):                  # "_설명" 같은 키는 주석으로 본다
            continue
        if not _LTREE_RE.match(str(path)) or not isinstance(items, list):
            raise MemdbError(f'토픽 씨앗 파일 꼴 오류: {fp}: {path}')
        lst = []
        for it in items:
            if isinstance(it, str):
                lst.append((it, []))
            elif isinstance(it, (list, tuple)) and it and isinstance(it[0], str):
                lst.append((it[0], list(it[1]) if len(it) > 1 and it[1] else []))
            else:
                raise MemdbError(f'토픽 씨앗 파일 꼴 오류: {fp}: {path}: {it!r}')
        out[path] = lst
    return out


_TOPIC_NAME_RE = re.compile(r'^[0-9a-z가-힣][0-9a-z가-힣_.-]{0,39}$')


def norm_topic(s):
    """소문자 · 앞뒤 공백 · [] 제거."""
    return str(s or '').strip().strip('[]').strip().lower()


def _topic_key(s):
    """찾기용 열쇠: norm_topic + 안쪽 공백도 뺀다(「gw 접속」 = 「gw접속」)."""
    return re.sub(r'\s+', '', norm_topic(s))


def split_names(v):
    """'a,b' · ['a', 'b,c'] · None → ['a', 'b', 'c'] (빈 것 뺌)."""
    if not v:
        return []
    if isinstance(v, str):
        v = [v]
    out = []
    for x in v:
        out += [p for p in (norm_topic(y) for y in re.split(r'[,·/]', str(x))) if p]
    return out


def topic_rows(conn, path):
    """그 path 와 조상 path 의 사전 행 [(path, name, aliases, description)] — 깊은 path 먼저. rollback 하지 않는다."""
    with conn.cursor() as c:
        c.execute("""select path::text, name, aliases, description from mem.topics
                     where path @> %s::ltree order by nlevel(path) desc, name""", (path,))
        return c.fetchall()


def _topic_lookup(rows):
    """열쇠(이름 · 별칭) → 정식 이름. 같은 열쇠가 여러 사전에 있으면 깊은 path 가 이긴다."""
    lk = {}
    for _p, name, aliases, _d in rows:
        for k in [name] + list(aliases or []):
            lk.setdefault(_topic_key(k), name)
    return lk


def topic_suggest(rows, x, n=2):
    """difflib 로 가까운 정식 이름 n 개(이름 · 별칭 모두와 견줌). 사전이 비면(씨앗 전 · ext.* 등) []."""
    lk = _topic_lookup(rows)
    out = []
    if not lk:                      # get_close_matches(n=0) 은 ValueError
        return out
    for k in difflib.get_close_matches(_topic_key(x), list(lk), n=len(lk), cutoff=0.0):
        if lk[k] not in out:
            out.append(lk[k])
        if len(out) >= n:
            break
    return out


def _unknown_topic_error(rows, x):
    near = ', '.join(topic_suggest(rows, x)) or '없음'
    return MemdbError(f'모르는 토픽: {x} (가까운 것: {near} — memdb topic add 로 추가)')


def resolve_topics(conn, path, names, allow_new=False, rows=None):
    """이름 · 별칭 → 정식 이름 목록(입력 순서, 중복 뺌). 8절 2.

    norm_topic 뒤 그 path 와 조상 path 사전에서 name 또는 aliases 일치(대소문자 · 공백 무시).
    없으면 MemdbError('모르는 토픽: x (가까운 것: a, b — memdb topic add 로 추가)').
    allow_new=True 면 그 path 사전에 새 이름으로 넣고 통과(commit 은 부른 쪽).
    rollback · commit 하지 않는다(apply_blocks 트랜잭션 안에서도 부른다).
    """
    rows = topic_rows(conn, path) if rows is None else rows
    lk = _topic_lookup(rows)
    out = []
    for x in split_names(names):
        name = lk.get(_topic_key(x))
        if name is None:
            if not allow_new:
                raise _unknown_topic_error(rows, x)
            if not _TOPIC_NAME_RE.match(x):
                raise MemdbError(f'토픽 이름 형식 오류: {x} (소문자 · 숫자 · 한글 · - _ . , 40자 이하, 공백 없음)')
            with conn.cursor() as c:
                c.execute("""insert into mem.topics(path, name) values (%s::ltree, %s)
                             on conflict (path, name) do nothing""", (path, x))
            name = x
            lk[_topic_key(x)] = x
        if name not in out:
            out.append(name)
    return out


def topic_names(conn, path):
    """그 path 에서 쓸 수 있는 정식 이름(깊은 사전 먼저, 사전 안은 이름순, 중복 뺌)."""
    out = []
    for _p, name, _a, _d in topic_rows(conn, path):
        if name not in out:
            out.append(name)
    return out


TOPIC_HINT_MAX = 300


def topic_hint(conn, path, max_chars=TOPIC_HINT_MAX):
    """PreCompact 요약 지시에 붙일 한 줄(사전 이름만, ≤ max_chars). 사전이 없으면 ''."""
    names = topic_names(conn, path)
    if not names:
        return ''
    head = '항목 앞에 [트랙] — 이 경로의 트랙: '
    s = head + ' · '.join(names)
    while len(s) > max_chars and names:
        names = names[:-1]
        s = head + ' · '.join(names) + ' · …'
    return s[:max_chars]


def _merge(a, b):
    out = list(a or [])
    for x in b or []:
        if x not in out:
            out.append(x)
    return out


def _check_aliases(conn, path, name, aliases):
    """그 path 와 조상 사전의 다른 토픽 이름 · 별칭과 겹치면 MemdbError(깊은 사전이 이겨 조상 토픽을 가리게 되므로)."""
    taken = {}
    for p, n, al, _d in reversed(topic_rows(conn, path)):
        if n == name:
            continue
        for k in [n] + list(al or []):
            taken[_topic_key(k)] = (p, n)
    for a in aliases:
        if _topic_key(a) in taken:
            p, n = taken[_topic_key(a)]
            raise MemdbError(f'{a} 는 이미 토픽 {n}({p}) 의 이름 · 별칭')


def topic_add(conn, path, name, aliases=None, desc=None):
    """사전에 넣기(있으면 별칭을 더하고, desc 를 주면 바꾼다). 반환 (새로 넣었나, 정식 이름)."""
    name = norm_topic(name)
    if not _TOPIC_NAME_RE.match(name):
        raise MemdbError(f'토픽 이름 형식 오류: {name} (소문자 · 숫자 · 한글 · - _ . , 40자 이하, 공백 없음)')
    aliases = [a for a in split_names(aliases) if _topic_key(a) != _topic_key(name)]
    _check_aliases(conn, path, name, aliases + [name])
    with conn.cursor() as c:
        c.execute('select aliases from mem.topics where path = %s::ltree and name = %s for update', (path, name))
        r = c.fetchone()
        if r is None:
            c.execute("""insert into mem.topics(path, name, aliases, description) values (%s::ltree, %s, %s, %s)""",
                      (path, name, aliases, desc or None))
            new = True
        else:
            c.execute("""update mem.topics set aliases = %s, description = coalesce(%s, description)
                         where path = %s::ltree and name = %s""", (_merge(r[0], aliases), desc, path, name))
            new = False
    conn.commit()
    return new, name


def topic_alias(conn, path, name, aliases):
    """NAME(그 path 또는 조상 사전에서 푼 것)에 별칭 더하기. 반환 (사전 path, 정식 이름, 더한 별칭 목록)."""
    rows = topic_rows(conn, path)
    canon = resolve_topics(conn, path, [name], rows=rows)[0]
    tpath, cur = next((p, a) for p, n, a, _d in rows if n == canon)
    add = [a for a in split_names(aliases) if _topic_key(a) not in {_topic_key(x) for x in [canon] + list(cur or [])}]
    if add:
        _check_aliases(conn, tpath, canon, add)
        with conn.cursor() as c:
            c.execute('update mem.topics set aliases = %s where path = %s::ltree and name = %s',
                      (_merge(cur, add), tpath, canon))
    conn.commit()
    return tpath, canon, add


def ltree_to_dir(path):
    """'ws' → 워크스페이스 최상위, 'ws.proj' → 그 아래 proj (라벨 그대로). 워크스페이스 밖이면 None."""
    labels = str(path).split('.')
    if labels[0] != WS_LABEL:
        return None
    return os.path.join(WS, *labels[1:])


def _history_desc(path, name):
    d = ltree_to_dir(path)
    fp = os.path.join(d, 'claude-sessions', f'HISTORY_{name}.md') if d else None
    if not fp or not os.path.isfile(fp):
        return ''
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            for ln in f:
                if ln.startswith('#'):
                    return clip(one_line(ln.lstrip('#')), 200)
    except OSError:
        pass
    return ''


def topic_seed(conn, seed=None):
    """8절 3 씨앗 넣기(멱등). 있는 행은 빠진 별칭만 더하고, 설명이 비었을 때만 채운다. 반환 (새로, 고침, 그대로)."""
    if seed is None:
        seed = load_topic_seed()
        if seed is None:
            raise MemdbError(f'토픽 씨앗 파일 없음: {TOPICS_FILE} (conf/topics.json.example 을 복사해 고친다)')
    new = upd = same = 0
    with conn.cursor() as c:
        for path, items in seed.items():
            for name, aliases in items:
                desc = _history_desc(path, name)
                c.execute('select aliases, description from mem.topics where path = %s::ltree and name = %s',
                          (path, name))
                r = c.fetchone()
                if r is None:
                    c.execute("""insert into mem.topics(path, name, aliases, description)
                                 values (%s::ltree, %s, %s, %s)""", (path, name, list(aliases), desc))
                    new += 1
                    continue
                al = _merge(r[0], [a for a in aliases if _topic_key(a) not in {_topic_key(x) for x in r[0] or []}])
                d = r[1] if (r[1] or '') else desc
                if al != list(r[0] or []) or (d or '') != (r[1] or ''):
                    c.execute("""update mem.topics set aliases = %s, description = %s
                                 where path = %s::ltree and name = %s""", (al, d, path, name))
                    upd += 1
                else:
                    same += 1
    conn.commit()
    return new, upd, same


def topics_lines(conn, path):
    """memdb topics: 사전(그 path + 조상) 한 줄씩 + 트랙별 열린 할 일 수 · 마지막 활동 날짜(그 path 정확히)."""
    rows = topic_rows(conn, path)
    act = track_activity(conn, path)
    with conn.cursor() as c:
        c.execute("""select t, count(*) from mem.items, unnest(case when topics = '{}' then array['']
                                                                    else topics end) t
                     where path = %s::ltree and kind = 'todo' and status = 'open' group by t""", (path,))
        opens = dict(c.fetchall())
    conn.rollback()
    out, seen = [], set()
    for p, name, aliases, desc in rows:
        if name in seen:
            continue
        seen.add(name)
        last = act.get(name, (None, False))[0]
        when = f'{last:%m-%d}' if last else '-----'
        al = f' · 별칭 {", ".join(aliases)}' if aliases else ''
        ds = f' · {one_line(desc)}' if desc else ''
        out.append(clip(f'{name}  열림 {opens.get(name, 0)} · 마지막 {when} · {p}{al}{ds}', LINE_MAX))
    other = {t: n for t, n in opens.items() if t and t not in seen}
    if other:
        out.append(clip('사전에 없는 토픽(열림): ' + ' · '.join(f'{t} {n}' for t, n in sorted(other.items())), LINE_MAX))
    if opens.get(''):
        out.append(f'(트랙 없음)  열림 {opens[""]}')
    return out


# 블록 줄 앞의 [이름] / [a,b] (8절 4). 「[#10001]」 같은 일감 번호는 토픽이 아니다
_TOPIC_TAG_RE = re.compile(r'^\[([0-9A-Za-z가-힣_. ,·/-]{1,80})\]\s*(.*)$', re.S)


def split_topic_tag(line):
    """'[openvpn] 할 일' → (['openvpn'], '할 일'). 태그가 없으면 (None, line)."""
    m = _TOPIC_TAG_RE.match(line or '')
    if not m or not m.group(2).strip():
        return None, line
    return split_names(m.group(1)), m.group(2).strip()


# ---------------------------------------------------------------- 네 블록 (PostCompact · memdb wrap 공용, 7절 5)

BLOCKS = {'현재 상태': 'context', '결정': 'decision', '할 일': 'todo', '끝난 일': 'done'}
# 제목 꼴이 조금 달라도 받는다: 공백을 모두 뺀 이름 → 블록 이름
_BLOCK_ALIAS = {'현재상태': '현재 상태', '결정': '결정', '결정사항': '결정', '할일': '할 일', '끝난일': '끝난 일'}
# 「## 제목」(# 뒤 공백 없이 숫자가 오는 「#10001」 같은 일감 번호 줄은 제목이 아니다)
_BLK_HEAD_RE = re.compile(r'^\s{0,3}#{1,6}(?:\s+|(?=[^\s#\d]))(.+?)\s*#*\s*$')
# # 없이 굵게만 쓴 한 줄 「**현재 상태**」「**할 일:**」
_BOLD_HEAD_RE = re.compile(r'^\s{0,3}\*\*([^*]+?)\*\*\s*[:：]?\s*$')
_HEAD_NUM_RE = re.compile(r'^(?:\d{1,2}[.)]|[①-⑳]|[IVXivx]{1,4}[.)])\s*')
_HEAD_TAIL_RE = re.compile(r'\s*(?:[(\[（【]|[—–-]\s).*$')
_BULLET_RE = re.compile(r'^\s*(?:[-*+•]|\d+[.)])\s+(.*)$')
_NONE_RE = re.compile(r'^\(?\s*없음\s*\)?[.。]?$')
_ISSUE5_RE = re.compile(r'(?<![\w&#])#(\d{5})(?!\d)')
DONE_DEDUP_DAYS = 30
_FIRST_CHANGED_RE = re.compile(r'[(（]\s*처음\s+(.+?)\s*(?:→|->)\s*바뀜\s*[)）]')


def issue_in(text):
    """글 안의 첫 일감 번호(#5자리) 또는 None."""
    m = _ISSUE5_RE.search(text or '')
    return '#' + m.group(1) if m else None


def block_name(head):
    """제목 글 → 네 블록 이름 중 하나 또는 None. 앞 번호 · 굵게 · 끝 쌍점 · 뒤 괄호/대시 덧붙임 · 공백 차이를 무시한다."""
    s = head.replace('*', '').strip()
    s = _HEAD_NUM_RE.sub('', s)
    s = _HEAD_TAIL_RE.sub('', s)
    s = re.sub(r'\s+', '', s).rstrip(':：')
    return _BLOCK_ALIAS.get(s)


def parse_blocks(text):
    """글 끝의 네 블록. 같은 제목이 여러 번이면 마지막 것. 반환 {이름: [항목 글]}."""
    lines = (text or '').split('\n')
    heads = []
    for i, ln in enumerate(lines):
        m = _BLK_HEAD_RE.match(ln) or _BOLD_HEAD_RE.match(ln)
        if m:
            heads.append((i, block_name(m.group(1))))
    out = {}
    for n, (i, name) in enumerate(heads):
        if name is None:
            continue
        end = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        items = []
        for ln in lines[i + 1:end]:
            if not ln.strip():
                continue
            m = _BULLET_RE.match(ln)
            if m:
                items.append(m.group(1).strip())
            elif items and ln[:1] in (' ', '\t'):
                items[-1] += ' ' + ln.strip()
            else:
                items.append(ln.strip())
        out[name] = [x for x in items if x and not _NONE_RE.match(x)]
    return out


def _norm_title(s):
    return clip(one_line(s), 200)


ALT_SIM = 0.45            # 12절 3: 대체 후보 — 제목 pg_trgm 유사도 하한
ALT_N = 3                 # 새 항목 하나에 보일 대체 후보 수
ALT_KINDS = ('decision', 'fact', 'todo')


def similar_items(conn, path, kind, title, exclude_id=None, limit=ALT_N, threshold=ALT_SIM):
    """12절 3: 같은 path(조상 포함 안 함) · 같은 kind 의 active/open 항목 가운데 제목 유사도(pg_trgm similarity)가
    threshold 이상인 상위 limit 건 → [(id, 유사도, 제목)]. rollback 하지 않는다."""
    if kind not in ALT_KINDS or not title:
        return []
    with conn.cursor() as c:
        c.execute("select set_config('pg_trgm.similarity_threshold', %s, true)", (str(threshold),))
        c.execute("""select id, round(similarity(title, %s)::numeric, 2), title from mem.items
                     where path = %s::ltree and kind = %s and status in ('active', 'open') and id <> %s
                       and title %% %s and similarity(title, %s) >= %s
                     order by similarity(title, %s) desc, id desc limit %s""",
                  (title, path, kind, exclude_id or 0, title, title, threshold, title, limit))
        return [(r[0], float(r[1]), r[2]) for r in c.fetchall()]


def alt_line(new_id, old_id, sim, old_title):
    """대체 후보: #새 ↔ #옛 (0.62) 「옛 제목」 — memdb supersede 옛 새   (≤ LINE_MAX)"""
    tail = f' — memdb supersede {old_id} {new_id}'
    head = f'대체 후보: #{new_id} ↔ #{old_id} ({sim:.2f}) '
    room = LINE_MAX - len(head) - len(tail) - 2
    return head + '「' + clip(one_line(old_title), max(room, 10)) + '」' + tail


def alt_candidates(conn, items):
    """새로 넣은 [(id, kind, path, 제목)] → [(새 id, 옛 id, 유사도, 옛 제목)]. 자동 대체는 하지 않는다."""
    out = []
    for iid, kind, path, title in items:
        for oid, sim, otitle in similar_items(conn, path, kind, title, exclude_id=iid):
            out.append((iid, oid, sim, otitle))
    return out


def reset_wrap_count(conn, path, session_id=None):
    """12절 2: wrap · PostCompact 블록이 들어왔다 — 그 path 의 세션(과 이 세션)의 human_since_wrap 을 0, last_wrap_at 을
    지금으로. commit 하지 않는다."""
    with conn.cursor() as c:
        c.execute("""update mem.sessions set human_since_wrap = 0, last_wrap_at = now()
                     where path = %s::ltree or session_id = %s""", (path, session_id or ''))


def apply_blocks(conn, path, text, session_id=None, source=None, title=None, summary_hash=None, commit=True,
                 default_topics=None, alt=True):
    """네 블록 글을 넣는다(PostCompact · memdb wrap 같은 규칙).

    - 글 전체 → summary(title, 해시 summary_hash; 없으면 path+글 기준이라 같은 글은 한 번만)
    - 현재 상태 → context(이전 active context 는 superseded, X→Y→X 면 옛 X 를 다시 active)
    - 결정 → decision(같은 제목 active 가 있으면 건너뜀)
    - 할 일 → todo open(같은 제목 open 이 있으면 건너뜀)
    - 끝난 일 → 같은 제목 open todo 를 done, 없으면 최근 30일 안 같은 제목 done(또는 done 된 todo)이 없을 때만 done 항목
    - 토픽(8절 4·5): 블록 줄이 「[이름] …」/「[a,b] …」 로 시작하면 그 토픽(태그는 제목에서 뺀다), 없으면
      default_topics(정식 이름 목록), 둘 다 없으면 트랙 없음. 태그의 이름을 하나도 못 풀면 그 줄은 트랙 없이
      (줄 글은 그대로) 넣고 unknown_topics 에 남긴다. context 는 줄들의 토픽 합, summary 는 쓰인 토픽 전부
    - 비밀값은 가린 뒤 넣는다(12절 1). 블록이 하나라도 있으면 그 path 의 세션 human_since_wrap 을 0 으로(12절 2)
    - alt(12절 3): 새로 넣은 결정 · 할 일마다 같은 path · 같은 kind 의 비슷한 열린 항목(대체 후보)을 r['alt'] 에
    반환 dict: summary_id · summary_new · blocks · missing · context · decision · todo · done_new ·
              done_close_ids · skip_decision · skip_todo · skip_done · no_topic · unknown_topics([(이름, [가까운 것])]) ·
              alt([(새 id, 옛 id, 유사도, 옛 제목)])
    """
    text = redact(text or '', blocks=True)[0]     # 닫힘 없는 <private> 이 뒤 블록을 지우지 않게(0.8.0)
    today = _dt.date.today()
    src = source or 'apply_blocks'
    r = {'summary_id': None, 'summary_new': False, 'context': 0, 'decision': 0, 'todo': 0, 'done_new': 0,
         'done_close_ids': [], 'skip_decision': 0, 'skip_todo': 0, 'skip_done': 0, 'no_topic': 0,
         'unknown_topics': [], 'alt': []}
    fresh = []                     # 새로 넣은 결정 · 할 일 [(id, kind, path, 제목)] — 대체 후보용
    blocks = parse_blocks(text)
    r['blocks'] = [k for k in BLOCKS if k in blocks]
    r['missing'] = [k for k in BLOCKS if k not in blocks] if text.strip() else []
    default_topics = list(default_topics or [])
    trows = None
    unknown = {}

    def tagged(x):
        """블록 줄 → (토픽 목록, 태그 뺀 글)."""
        nonlocal trows
        names, rest = split_topic_tag(x)
        if names is None:
            return list(default_topics), x
        if trows is None:
            trows = topic_rows(conn, path)
        lk = _topic_lookup(trows)
        got, bad = [], []
        for n in names:
            canon = lk.get(_topic_key(n))
            if canon is None:
                bad.append(n)
            elif canon not in got:
                got.append(canon)
        for n in bad:
            unknown.setdefault(n, topic_suggest(trows, n))
        return (got, rest) if got else ([], x)

    lines = {k: [tagged(x) for x in blocks.get(k) or []] for k in BLOCKS}
    used = []
    for k in BLOCKS:
        for ts, _x in lines[k]:
            used = _merge(used, ts)
    if text.strip():
        h = summary_hash or item_hash('memdb-blocks', 'summary', path, text)
        r['summary_id'], r['summary_new'] = add_item(
            conn, path, 'summary', title or f'요약 {_dt.datetime.now():%m-%d %H:%M}', body=text,
            issue=issue_in(text), session_id=session_id, source=src, hash_=h, commit=False, topics=used)
    with conn.cursor() as c:
        cur = lines['현재 상태']
        if cur:
            c.execute("""select id from mem.items where path = %s::ltree and kind = 'context' and status = 'active'
                         order by id desc limit 1""", (path,))
            before = c.fetchone()
            body = '\n'.join('- ' + x for _ts, x in cur)
            ctx_topics = []
            for ts, _x in cur:
                ctx_topics = _merge(ctx_topics, ts)
            iid, _ = add_item(conn, path, 'context', _norm_title(cur[0][1]), body=body, issue=issue_in(body),
                              session_id=session_id, source=src, commit=False, topics=ctx_topics)
            c.execute('select status from mem.items where id = %s', (iid,))
            now_active = c.fetchone()[0] == 'active'
            r['context'] = int(now_active and (before is None or before[0] != iid))
            if r['context'] and not ctx_topics:
                r['no_topic'] += 1
        for ts, x in lines['결정']:
            t = _norm_title(x)
            c.execute("""select 1 from mem.items where path = %s::ltree and kind = 'decision'
                         and status = 'active' and title = %s limit 1""", (path, t))
            if c.fetchone():
                r['skip_decision'] += 1
                continue
            m = _FIRST_CHANGED_RE.search(x)       # 9절 3: 「(처음 X → 바뀜)」 은 줄 그대로 + 경과 줄을 본문에
            dbody = (x + f'\n경과: 처음 {m.group(1).strip()} → 바뀜') if m else (x if len(x) > 200 else None)
            nid, new = add_item(conn, path, 'decision', t, body=dbody, issue=issue_in(x),
                                session_id=session_id, source=src, commit=False, topics=ts)
            if new:
                fresh.append((nid, 'decision', path, t))
            r['decision' if new else 'skip_decision'] += 1
            r['no_topic'] += int(new and not ts)
        for ts, x in lines['할 일']:
            t = _norm_title(x)
            c.execute("""select 1 from mem.items where path = %s::ltree and kind = 'todo'
                         and status = 'open' and title = %s limit 1""", (path, t))
            if c.fetchone():
                r['skip_todo'] += 1
                continue
            nid, new = add_item(conn, path, 'todo', t, body=x if len(x) > 200 else None, issue=issue_in(x),
                                session_id=session_id, source=src, commit=False, topics=ts)
            if new:
                fresh.append((nid, 'todo', path, t))
            r['todo' if new else 'skip_todo'] += 1
            r['no_topic'] += int(new and not ts)
        for ts, x in lines['끝난 일']:
            t = _norm_title(x)
            mark = f'끝남({today:%m-%d}, 요약)'
            c.execute("""update mem.items set status = 'done', updated_at = now(),
                                body = case when coalesce(body, '') = '' then %s
                                            else body || E'\\n\\n' || %s end
                         where path = %s::ltree and kind = 'todo' and status = 'open' and title = %s
                         returning id""", (mark, mark, path, t))
            closed = [row[0] for row in c.fetchall()]
            if closed:
                r['done_close_ids'] += sorted(closed)
                continue
            c.execute("""select 1 from mem.items
                         where path = %s::ltree and title = %s and (
                               (kind = 'done' and status in ('active', 'done')
                                and coalesce(happened_on, created_at::date) >= current_date - %s)
                            or (kind = 'todo' and status = 'done'
                                and updated_at >= now() - make_interval(days => %s)))
                         limit 1""", (path, t, DONE_DEDUP_DAYS, DONE_DEDUP_DAYS))
            if c.fetchone():
                r['skip_done'] += 1
                continue
            _, new = add_item(conn, path, 'done', t, body=x if len(x) > 200 else None, issue=issue_in(x),
                              session_id=session_id, source=src, commit=False, topics=ts)
            r['done_new' if new else 'skip_done'] += 1
            r['no_topic'] += int(new and not ts)
    r['unknown_topics'] = list(unknown.items())
    if r['blocks']:
        reset_wrap_count(conn, path, session_id)
    if alt and fresh:
        r['alt'] = alt_candidates(conn, fresh)
    if commit:
        conn.commit()
    return r


# ---------------------------------------------------------------- 뜻 후보 「미확인」 (12절 2)

UNCONF_MIN_HUMAN = 3      # wrap · 요약 블록 뒤 사람 입력이 이만큼 이상이면 후보를 뽑는다
UNCONF_MAX = 10           # 한 세션 최대
UNCONF_DAYS = 14          # 이보다 오래된 미확인은 상태 주입 줄에서 빠진다
UNCONF_LINES = 30         # 입력 하나에서 보는 줄 수 상한(붙여 넣은 긴 글이 후보를 쏟아내지 않게)
UNCONF_SCAN = 200         # 한 번에 보는 사람 입력 수 상한(마지막 wrap 뒤 가장 최근 것부터 — 훅 시간 안에 끝나게)
UNCONF_KINDS = ('decision', 'todo', 'fact', 'done')
# 규칙(모델 호출 0) — 위에서부터 먼저 맞는 것 하나. 끝남 > 금지 · 보존(fact) > 결정 > 할 일
_UC_RULES = (
    ('done', '끝남 꼴', re.compile(r'(?<![\w&#])#\d{4,6}(?!\d).*?(?:완료|닫아|닫자|닫았|끝(?:났|냈|내|남|$|\s|[.!]))')),
    ('fact', '금지 · 보존 꼴', re.compile(r'(?:하지|지우지|건드리지|삭제하지|손대지|없애지|바꾸지|올리지|커밋하지)\s*마'
                                       r'|금지|지우면\s*안|삭제\s*금지')),
    ('decision', '결정 꼴', re.compile(r'(?:으?로|게|대로)\s*(?:하자|가자|진행하자|정하자)|(?:하자|가자)(?:$|[\s.!,])'
                                      r'|진행해|정해(?:줘|$|[\s.!,])|추천대로'
                                      r'|(?<![A-Za-z0-9])[A-H]\s?안(?:으로|이|대로|을|$|[\s.,!])'
                                      r'|(?<![A-Za-z0-9])[A-H]\s?(?:으로|로)(?![가-힣])')),
    ('todo', '할 일 꼴', re.compile(r'해\s*줘|해\s*주세요|해\s*주라|까지(?![가-힣])|(?<![\d/])\d{1,2}/\d{1,2}(?![\d/])'
                                  r'|\d{1,2}\s*월\s*\d{1,2}\s*일|기한')),
)
_UC_SKIP_PREFIX = ('$ ', '>', '|', '```', '    ', '\t', '#!', '{', '[')
_UC_SPLIT_RE = re.compile(r'(?<=[.!?。])\s+')
_UC_SRC_RE = r'\.jsonl:[0-9]+$'


def unconfirmed_rule(line):
    """한 줄 → (kind, 규칙 이름) 또는 None."""
    for kind, label, rx in _UC_RULES:
        if rx.search(line):
            return kind, label
    return None


def _uc_segments(text):
    out = []
    for ln in (text or '').split('\n')[:UNCONF_LINES]:
        ln = ln.strip()
        if not ln or ln.startswith(_UC_SKIP_PREFIX):
            continue
        for seg in (_UC_SPLIT_RE.split(ln) if len(ln) > 200 else [ln]):
            seg = seg.strip()
            if 4 <= len(seg) <= 400:
                out.append(seg)
    return out


def make_unconfirmed(conn, session_id, force=False, commit=True, time_budget=None):
    """12절 2: wrap 없이 지나간 구간(마지막 wrap/요약 블록 뒤)의 사람 입력(raw 「사람 입력:」)에서 규칙으로 뜻 후보를 뽑아
    status 'unconfirmed' 항목으로 넣는다. human_since_wrap < 3 이면(force 가 아니면) 아무것도 안 한다.
    한 세션 최대 UNCONF_MAX(이미 뽑은 것 포함), 같은 글은 한 번(해시 — 다시 돌려도 늘지 않음), 출처는 그 입력의 줄.
    한 번에 마지막 wrap 뒤 가장 최근 입력 min(human_since_wrap, UNCONF_SCAN) 개만 본다 — 같은 턴 안에서 wrap 한
    입력은 wrap 뒤에 추출되어 created_at 이 last_wrap_at 보다 늦지만 human_since_wrap 에는 들지 않으므로(훅이 wrap
    줄 뒤 입력만 센다), 수로 잘라 그 입력을 후보 원천에서 뺀다. force 면 UNCONF_SCAN 개.
    time_budget(초)을 주면 그 안에서만 줄을 훑는다(훅).
    반환 (새로 넣은 수, 설명, 다 했나) — 다 했나는 시간으로 일부만 훑었으면 False(훅이 따라잡기에 다시 맡긴다)."""
    import time as _time
    deadline = _time.monotonic() + time_budget if time_budget is not None else None
    if not session_id:
        return 0, '', True
    with conn.cursor() as c:
        c.execute("""select path::text, human_since_wrap, last_wrap_at from mem.sessions where session_id = %s""",
                  (session_id,))
        row = c.fetchone()
        if not row or not row[0]:
            return 0, '', True
        path, n_human, wrap_at = row
        if n_human < UNCONF_MIN_HUMAN and not force:
            return 0, '', True
        c.execute(f"""select count(*) from mem.items where session_id = %s and kind <> 'raw'
                                                      and source ~ '{_UC_SRC_RE}'""", (session_id,))
        room = UNCONF_MAX - c.fetchone()[0]
        if room <= 0:
            return 0, f'미확인 후보 상한 {UNCONF_MAX}', True
        scan = UNCONF_SCAN if force else min(max(n_human, 0), UNCONF_SCAN)
        c.execute("""select * from (select id, body, source, happened_on from mem.items
                                     where session_id = %s and kind = 'raw' and title like '사람 입력:%%'
                                       and created_at > coalesce(%s, '-infinity'::timestamptz)
                                     order by id desc limit %s) h order by id""", (session_id, wrap_at, scan))
        humans = c.fetchall()
    seen, new, late = set(), 0, False
    for _hid, body, src, on in humans:
        if deadline is not None and _time.monotonic() > deadline:
            late = True
            break
        for seg in _uc_segments(body):
            rule = unconfirmed_rule(seg)
            if not rule:
                continue
            key = re.sub(r'[\s\W_]+', '', seg.lower())
            if not key or key in seen:
                continue
            seen.add(key)
            kind, label = rule
            h = item_hash('memdb-unconfirmed', path, session_id, key)
            _, created = add_item(conn, path, kind, clip(seg, 150), status='unconfirmed',
                                  body=f'규칙 후보({label}) — 사람 입력 원문:\n{clip(body, 600)}',
                                  issue=issue_in(seg), happened_on=on, session_id=session_id, source=src,
                                  hash_=h, commit=False)
            new += int(created)
            if new >= room:
                break
        if new >= room:
            break
    if commit:
        conn.commit()
    return new, f'미확인 후보 {new}건(입력 {len(humans)}' + (', 시간으로 일부만)' if late else ')'), not late


def pending_lines(conn, path, limit=30):
    """memdb pending: 그 path 의 미확인 후보 한 줄씩(최신 먼저) + 쓰는 법 한 줄."""
    with conn.cursor() as c:
        c.execute("""select id, happened_on, kind, status, path, title, issue, topics,
                            created_at < now() - make_interval(days => %s), count(*) over ()
                     from mem.items where path = %s::ltree and status = 'unconfirmed'
                     order by id desc limit %s""", (UNCONF_DAYS, path, limit))
        rows = c.fetchall()
    conn.rollback()
    if not rows:
        return []
    out = [f'미확인 후보 {rows[0][9]}건 — {path} (kind 는 규칙이 짐작한 것)']
    for r in rows:
        out.append(fmt_item_line(r[:8], topics=r[7]) if not r[8] else
                   clip(fmt_item_line(r[:8], width=LINE_MAX - 9, topics=r[7]) + ' (14일 넘음)', LINE_MAX))
    if rows[0][9] > len(rows):
        out.append(f'… {rows[0][9] - len(rows)}건 더')
    out.append('확정: memdb confirm ID [--kind decision|todo|fact|done] · 버림: memdb dismiss ID…')
    return out


def confirm_item(conn, iid, kind=None):
    """미확인 후보를 정식 항목으로(12절 2). kind 를 주면 그것으로, 아니면 짐작한 kind. 할 일은 open, 그 밖은 active.
    끝남(done)이면 같은 path 의 같은 제목 열린 할 일을 닫는다. 반환 (kind, 닫은 할 일 id, 대체 후보)."""
    with conn.cursor() as c:
        c.execute('select kind, status, path::text, title from mem.items where id = %s for update', (iid,))
        r = c.fetchone()
        if not r:
            conn.rollback()
            raise MemdbError(f'#{iid} 없음')
        okind, status, path, title = r
        if status != 'unconfirmed':
            conn.rollback()
            raise MemdbError(f'#{iid} 는 미확인 후보가 아님 (status {status})')
        k = kind or okind
        if k not in UNCONF_KINDS:
            conn.rollback()
            raise MemdbError(f'kind 는 {" · ".join(UNCONF_KINDS)} 중 하나')
        c.execute("""update mem.items set kind = %s, status = %s, updated_at = now() where id = %s""",
                  (k, 'open' if k == 'todo' else 'active', iid))
        closed = []
        if k == 'done':
            mark = f'끝남({_dt.date.today():%m-%d}, 미확인 #{iid} 확정)'
            c.execute("""update mem.items set status = 'done', updated_at = now(),
                                body = case when coalesce(body, '') = '' then %s else body || E'\\n\\n' || %s end
                         where path = %s::ltree and kind = 'todo' and status = 'open' and title = %s
                         returning id""", (mark, mark, path, title))
            closed = sorted(x[0] for x in c.fetchall())
    alts = alt_candidates(conn, [(iid, k, path, title)]) if k in ALT_KINDS else []
    conn.commit()
    return k, closed, alts


def dismiss_items(conn, ids):
    """미확인 후보를 버린다(status invalid). 반환 (버린 id, 후보가 아니어서 건너뛴 id)."""
    with conn.cursor() as c:
        c.execute("""update mem.items set status = 'invalid', updated_at = now()
                     where id = any(%s) and status = 'unconfirmed' returning id""", (list(ids),))
        done = sorted(r[0] for r in c.fetchall())
    conn.commit()
    return done, [i for i in ids if i not in done]


def state_notice(conn, path):
    """상태 주입의 한 줄(12절 2·3): 미확인 후보 N건(14일 안) · 요약(PostCompact)이 3일 안에 넣은 결정 · 사실 · 할 일 중
    대체 후보가 있는 것 K건. 둘 다 0 이면 ''. rollback 하지 않는다."""
    with conn.cursor() as c:
        c.execute("""select count(*) from mem.items where path = %s::ltree and status = 'unconfirmed'
                       and created_at >= now() - make_interval(days => %s)""", (path, UNCONF_DAYS))
        n = c.fetchone()[0]
        c.execute("select set_config('pg_trgm.similarity_threshold', %s, true)", (str(ALT_SIM),))
        c.execute("""select count(*) from mem.items n
                     where n.path = %s::ltree and n.kind = any(%s) and n.status in ('active', 'open')
                       and n.source like 'PostCompact:%%' and n.created_at >= now() - interval '3 days'
                       and exists (select 1 from mem.items o
                                    where o.path = n.path and o.kind = n.kind and o.id <> n.id
                                      and o.status in ('active', 'open')
                                      and o.title %% n.title and similarity(o.title, n.title) >= %s)""",
                  (path, list(ALT_KINDS), ALT_SIM))
        k = c.fetchone()[0]
    parts = []
    if n:
        parts.append(f'미확인 후보 {n}건(wrap 없이 끝난 세션) — memdb pending')
    if k:
        parts.append(f'대체 후보 {k}건(요약에서 넣은 항목) — memdb hygiene')
    return ' · '.join(parts)


# ---------------------------------------------------------------- 위생 보고 (12절 3)

HYGIENE_OLD_TODO_DAYS = 90
HYGIENE_SHOW = 5


def _sim_pairs(conn, path, kind, status, exclude=(), threshold=ALT_SIM, limit=200):
    with conn.cursor() as c:
        c.execute("select set_config('pg_trgm.similarity_threshold', %s, true)", (str(threshold),))
        c.execute("""select a.id, b.id, round(similarity(a.title, b.title)::numeric, 2), a.title, b.title
                     from mem.items a join mem.items b
                       on b.path = a.path and b.kind = a.kind and b.status = a.status and b.id > a.id
                      and b.title %% a.title
                     where a.path <@ %s::ltree and not (a.path <@ any(%s::ltree[]))
                       and a.kind = %s and a.status = %s and similarity(a.title, b.title) >= %s
                     order by 3 desc, b.id desc limit %s""",
                  (path, list(exclude), kind, status, threshold, limit))
        return c.fetchall()


def hygiene(conn, path, exclude=()):
    """memdb hygiene: path(와 자손 — exclude 의 path 아래는 뺀다)의 유사 열린 할 일 쌍 · 유사 결정 쌍(둘 다 active) ·
    90일 넘은 열린 할 일 수 · 14일 넘은 미확인 수. 반환 (줄 목록, 수 dict)."""
    todo_pairs = _sim_pairs(conn, path, 'todo', 'open', exclude)
    dec_pairs = _sim_pairs(conn, path, 'decision', 'active', exclude)
    with conn.cursor() as c:
        c.execute("""select count(*) filter (where kind = 'todo' and status = 'open'
                                               and coalesce(happened_on, created_at::date)
                                                   < current_date - %s),
                            count(*) filter (where status = 'unconfirmed'
                                               and created_at < now() - make_interval(days => %s))
                     from mem.items where path <@ %s::ltree and not (path <@ any(%s::ltree[]))""",
                  (HYGIENE_OLD_TODO_DAYS, UNCONF_DAYS, path, list(exclude)))
        old_todo, old_unc = c.fetchone()
    conn.rollback()
    cnt = {'todo_pairs': len(todo_pairs), 'decision_pairs': len(dec_pairs), 'old_todos': old_todo,
           'old_unconfirmed': old_unc}
    out = [f'[memdb 위생 — {path} · {_dt.datetime.now():%Y-%m-%d %H:%M}]'
           + (f' (뺀 아래 path: {", ".join(exclude)})' if exclude else '')]

    def pair_lines(title, pairs):
        out.append(f'{title} {len(pairs)}' + (f'{"+" if len(pairs) >= 200 else ""} (유사도 ≥{ALT_SIM})' if pairs else ''))
        for a, b, sim, ta, tb in pairs[:HYGIENE_SHOW]:
            tail = f' — memdb supersede {a} {b}'
            room = (LINE_MAX - len(f'- #{a} ↔ #{b} ({sim:.2f}) 「」 / 「」') - len(tail)) // 2
            out.append(f'- #{a} ↔ #{b} ({sim:.2f}) 「{clip(one_line(ta), room)}」 / 「{clip(one_line(tb), room)}」{tail}')
        if len(pairs) > HYGIENE_SHOW:
            out.append(f'  … {len(pairs) - HYGIENE_SHOW}쌍 더')
    pair_lines('비슷한 열린 할 일 쌍', todo_pairs)
    pair_lines('비슷한 결정 쌍(둘 다 active)', dec_pairs)
    out.append(f'{HYGIENE_OLD_TODO_DAYS}일 넘은 열린 할 일 {old_todo} · {UNCONF_DAYS}일 넘은 미확인 {old_unc}'
               + (' — memdb pending' if old_unc else ''))
    return out, cnt


def hygiene_to_inbox(conn, path, lines, cnt):
    """위생 보고를 그 path 의 inbox 에 note 로(볼 것이 없으면 넣지 않음). 반환 (note id, inbox id) 또는 None."""
    if not any(cnt.values()):
        return None
    nid = note_put(conn, path, f'위생 보고 {_dt.date.today():%Y-%m-%d}', '\n'.join(lines))
    body = (f'주간 위생: 비슷한 할 일 쌍 {cnt["todo_pairs"]} · 결정 쌍 {cnt["decision_pairs"]} · '
            f'{HYGIENE_OLD_TODO_DAYS}일 넘은 할 일 {cnt["old_todos"]} · 오래된 미확인 {cnt["old_unconfirmed"]}')
    iid = inbox_put(conn, path, body=body, from_path=path, note_id=nid)
    return nid, iid


def hygiene_roots(fp=None):
    """주 1회 자동 위생의 대상 루트 path: conf/memdb_roots 각 줄의 폴더 ltree(글자 그대로).
    시험용 env MEMDB_HYGIENE_PATHS(쉼표로 ltree)가 있으면 그것만."""
    env = os.environ.get('MEMDB_HYGIENE_PATHS')
    if env is not None:
        return [x.strip() for x in env.split(',') if x.strip()]
    out = []
    for _s, d, _rec in read_roots(fp) or []:
        lt = root_ltree(d)
        if lt not in out:
            out.append(lt)
    return out


# ---------------------------------------------------------------- 비밀값 훑기 (12절 1)

# (표, 칸들, path 칸) — path 칸이 None 이면 --path 를 주었을 때 건너뛴다
REDACT_TABLES = (
    ('items', ('title', 'body'), 'path'),
    ('notes', ('title', 'body'), 'path'),
    ('inbox', ('body',), 'to_path'),
    ('tasks', ('title', 'body', 'result'), 'to_path'),
    ('hook_events', ('note',), None),
)


def redact_scan(conn, path=None, apply=False, show=30):
    """이미 들어간 글에서 redact 에 걸리는 것을 센다(값은 보이지 않고 표 · id · 종류 · 개수만). apply 면 먼저 백업하고
    제자리에서 가린다(updated_at 은 그대로 — 트랙 활동 시각이 바뀌지 않게). 반환 줄 목록."""
    found = []                               # (표, id, kind 또는 '', {종류: 개수}, {칸: 가린 글})
    for table, cols, pcol in REDACT_TABLES:
        if path and pcol is None:
            continue
        cond = ' or '.join(f'{c} ~* %s' for c in cols)
        params = [REDACT_SQL_RE] * len(cols)
        where = f'({cond})'
        if path:
            where += f' and {pcol} <@ %s::ltree'
            params.append(path)
        kind_col = 'kind' if table == 'items' else "''"
        with conn.cursor(name=f'redact_scan_{table}') as c:
            c.itersize = 500
            c.execute(f'select id, {kind_col}, {", ".join(cols)} from mem.{table} where {where} order by id', params)
            for r in c:
                hits, new = {}, {}
                for col, val in zip(cols, r[2:]):
                    t, h = redact(val)
                    if h:
                        new[col] = clip(one_line(t), 200) if (table, col) in (('items', 'title'),
                                                                             ('notes', 'title')) else t
                        for k, v in h.items():
                            hits[k] = hits.get(k, 0) + v
                if hits:
                    found.append((table, r[0], r[1], hits, new))
    conn.rollback()
    by_kind, by_table = {}, {}
    for table, _i, _k, hits, _n in found:
        by_table[table] = by_table.get(table, 0) + 1
        for k, v in hits.items():
            by_kind[k] = by_kind.get(k, 0) + v
    scope = path or '전체'
    out = [f'비밀값 훑기 — {scope}: 걸린 행 {len(found)}'
           + (' (' + ' · '.join(f'{t} {n}' for t, n in sorted(by_table.items())) + ')' if found else '')]
    if found:
        out.append(clip('종류: ' + ' · '.join(f'{k} {v}' for k, v in sorted(by_kind.items(), key=lambda kv: -kv[1])),
                        LINE_MAX))
    for table, iid, kind, hits, _n in found[:show]:
        out.append(clip(f'- {table}#{iid}' + (f' {kind}' if kind else '') + ': '
                        + ' · '.join(f'{k} {v}' for k, v in sorted(hits.items())), LINE_MAX))
    if len(found) > show:
        out.append(f'… {len(found) - show}행 더')
    if apply and found:
        bk, _size, _rm = backup(conn)
        with conn.cursor() as c:
            for table, iid, _k, _h, new in found:
                sets = ', '.join(f'{col} = %s' for col in new)
                c.execute(f'update mem.{table} set {sets} where id = %s', list(new.values()) + [iid])
        conn.commit()
        out.append(f'가림 적용 {len(found)}행 (먼저 백업: {bk})')
    elif found:
        out.append('바꾸지 않음(읽기만) — 가리려면 --apply (먼저 백업)')
    return out


# ---------------------------------------------------------------- export (7절 8)

EXPORT_PREVIEW = 300


def export_md(conn, path, since=None):
    """DB → 마크다운. 절: 현재 상태 · 열린 할 일 · 최근 결정 · 끝난 일 · 마무리/요약 목록(날짜순, 제목 + 앞 300자).

    path 는 정확히 그 path 만. since 는 결정 · 끝난 일 · 요약에 건다(열린 할 일 · 현재 상태는 늘 전부).
    """
    since_d = _date(since) if since else None
    sw, sp = ('', []) if since_d is None else (' and coalesce(happened_on, created_at::date) >= %s', [since_d])
    with conn.cursor() as c:
        c.execute("""select id, happened_on, title, body, issue from mem.items
                     where path = %s::ltree and kind = 'context' and status = 'active'
                     order by id desc limit 1""", (path,))
        ctx = c.fetchone()
        c.execute("""select id, happened_on, title, body, issue from mem.items
                     where path = %s::ltree and kind = 'todo' and status = 'open'
                     order by happened_on nulls first, id""", (path,))
        todos = c.fetchall()
        c.execute("""select id, happened_on, title, body, issue from mem.items
                     where path = %s::ltree and kind = 'decision' and status = 'active'""" + sw +
                  ' order by happened_on nulls first, id', [path] + sp)
        decs = c.fetchall()
        c.execute("""select id, coalesce(case when kind = 'todo' then updated_at::date end, happened_on),
                            title, body, issue from mem.items
                     where path = %s::ltree and ((kind = 'done' and status in ('active', 'done'))
                                                 or (kind = 'todo' and status = 'done'))""" +
                  ('' if since_d is None else
                   " and coalesce(case when kind = 'todo' then updated_at::date end, happened_on,"
                   " created_at::date) >= %s") +
                  ' order by 2 nulls first, id', [path] + sp)
        dones = c.fetchall()
        c.execute("""select id, happened_on, title, body, issue from mem.items
                     where path = %s::ltree and kind = 'summary' and status = 'active'""" + sw +
                  ' order by happened_on nulls first, id', [path] + sp)
        sums = c.fetchall()
    conn.rollback()

    def d(on):
        return on.isoformat() if on else '----------'

    def iss(r):
        return f' [{r[4]}]' if r[4] and r[4] not in (r[2] or '') else ''

    out = [f'# memdb 내보내기 — {path}',
           '',
           f'- 만든 때: {_dt.datetime.now():%Y-%m-%d %H:%M}' + (f' · 기준일 {since_d} 이후' if since_d else ''),
           f'- 항목: 할 일 {len(todos)} · 결정 {len(decs)} · 끝난 일 {len(dones)} · 요약 {len(sums)}',
           '', '## 현재 상태', '']
    if ctx:
        out.append(f'**{one_line(ctx[2])}** (#{ctx[0]} {d(ctx[1])}){iss(ctx)}')
        if (ctx[3] or '').strip():
            out += ['', ctx[3].strip()]
    else:
        out.append('- 없음')
    out += ['', '## 열린 할 일', '']
    out += [f'- [ ] {one_line(r[2])}{iss(r)} (#{r[0]} {d(r[1])})' for r in todos] or ['- 없음']
    out += ['', '## 최근 결정', '']
    for r in decs:
        out.append(f'- {d(r[1])} {one_line(r[2])}{iss(r)} (#{r[0]})')
        if r[3] and one_line(r[3]) != one_line(r[2]):
            out.append('  ' + clip(one_line(r[3]), EXPORT_PREVIEW))
    if not decs:
        out.append('- 없음')
    out += ['', '## 끝난 일', '']
    out += [f'- [x] {d(r[1])} {one_line(r[2])}{iss(r)} (#{r[0]})' for r in dones] or ['- 없음']
    out += ['', '## 마무리/요약 목록', '']
    for r in sums:
        out += [f'### {d(r[1])} {one_line(r[2])} (#{r[0]})', '',
                clip(one_line(r[3]), EXPORT_PREVIEW) or '(본문 없음)', '']   # 한 줄로(본문 제목이 절을 깨지 않게)
    if not sums:
        out.append('- 없음')
    return '\n'.join(out).rstrip() + '\n'


# ---------------------------------------------------------------- import (3절)

_HEAD_RE = re.compile(r'^(#{1,3})[ \t]+(\S.*)$')
_FENCE_RE = re.compile(r'^\s*(```|~~~)')
_FULL_DATE = re.compile(r'(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)')
_MMDD = re.compile(r'(?<![\d#\-.])(\d{2})-(\d{2})(?![\d\-])')
_ISSUE = re.compile(r'(?<![\w&#])#(\d{5})(?!\d)')


def _heading_date(text, ctx_year, today):
    """제목의 날짜. 2026-12-15 먼저, 없으면 12-15(연도는 파일 문맥). 반환 (date|None, 쓴 연도)."""
    for m in _FULL_DATE.finditer(text):
        try:
            d = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return d, d.year
        except ValueError:
            continue
    for m in _MMDD.finditer(text):
        try:
            d = _dt.date(ctx_year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            continue
        if d > today + _dt.timedelta(days=1):
            try:
                d = d.replace(year=ctx_year - 1)
            except ValueError:
                continue
        return d, ctx_year
    return None, ctx_year


def parse_md(text, default_year, today=None):
    """마크다운을 #·##·### 제목 단위로 자른다. ``` 안의 # 은 제목이 아니다.

    반환: [{title, line(1부터), level, body, date}] — 본문이 비고 바로 아래가 더 깊은 제목인 묶음 제목은 뺀다.
    """
    today = today or _dt.date.today()
    lines = text.split('\n')
    m0 = _FULL_DATE.search(text)
    ctx_year = int(m0.group(1)) if m0 else default_year
    chunks, cur, fence = [], {'title': None, 'line': 1, 'level': 0, 'own': None, 'body': []}, False
    for i, ln in enumerate(lines, 1):
        if _FENCE_RE.match(ln):
            fence = not fence
        m = None if fence else _HEAD_RE.match(ln)
        if m:
            chunks.append(cur)
            title = m.group(2).strip()
            own, ctx_year = _heading_date(title, ctx_year, today)
            cur = {'title': title, 'line': i, 'level': len(m.group(1)), 'own': own, 'body': []}
        else:
            cur['body'].append(ln)
    chunks.append(cur)

    out, stack = [], []   # stack: (level, date)
    for idx, ch in enumerate(chunks):
        lvl = ch['level']
        while stack and stack[-1][0] >= lvl:
            stack.pop()
        parent = next((d for _, d in reversed(stack) if d), None)
        date = ch['own'] or parent
        stack.append((lvl, ch['own']))
        body = '\n'.join(ch['body']).strip('\n').rstrip()
        if ch['title'] is None:
            if not body.strip():
                continue
        elif not body.strip():
            nxt = chunks[idx + 1] if idx + 1 < len(chunks) else None
            if nxt is None or nxt['level'] > lvl:
                continue
        out.append({'title': ch['title'], 'line': ch['line'], 'level': lvl, 'body': body, 'date': date})
    return out


_PRUNE = {'.git', 'node_modules', 'vendor', '.venv', 'venv', '__pycache__', '.idea', '.cache'}


def find_session_dirs(d):
    """DIR 이 claude-sessions 면 그것, 아니면 그 아래 모든 claude-sessions(그 안은 더 찾지 않음)."""
    d = os.path.realpath(d)
    if not os.path.isdir(d):
        raise MemdbError(f'폴더 없음: {d}')
    if os.path.basename(d) == 'claude-sessions':
        return [d]
    found = []
    for root, dirs, _files in os.walk(d):
        if 'claude-sessions' in dirs:
            found.append(os.path.join(root, 'claude-sessions'))
        dirs[:] = sorted(x for x in dirs if x != 'claude-sessions' and x not in _PRUNE)
    return sorted(found)


def _kind_for(rel):
    parts = rel.split('/')
    if parts[0] == 'details':
        return 'raw'
    if len(parts) == 1 and parts[0] == 'SESSION_SUMMARY.md':
        return 'summary'
    if len(parts) == 1 and parts[0].startswith('HISTORY_'):
        return 'history'
    return 'raw'


def import_dirs(conn, dirs, dry_run=False, log=None):
    """claude-sessions 마크다운(.md 만) 가져오기. 반환 통계 dict."""
    today = _dt.date.today()
    sdirs = []
    for d in dirs:
        for s in find_session_dirs(d):
            if s not in sdirs:
                sdirs.append(s)
    st = dict(dirs=len(sdirs), files=0, items=0, new=0, dated=0, contexts=0, by_kind={})
    for sd in sdirs:
        path = dir_to_ltree(os.path.dirname(sd))
        files = []
        for root, dnames, fnames in os.walk(sd):
            dnames[:] = sorted(x for x in dnames if x not in _PRUNE)
            files += [os.path.join(root, f) for f in fnames if f.endswith('.md')]
        for fp in sorted(files):
            rel = os.path.relpath(fp, sd)
            kind = _kind_for(rel)
            try:
                with open(fp, encoding='utf-8', errors='replace') as f:
                    text = f.read().replace('\x00', '')
                year = _dt.date.fromtimestamp(os.path.getmtime(fp)).year
            except OSError as e:
                if log:
                    log(f'건너뜀 {fp}: {_first_line(e)}')
                continue
            chunks = parse_md(text, year, today)
            st['files'] += 1
            if not chunks:
                continue
            ctx_idx = None
            if kind == 'summary':
                best = None
                for i, ch in enumerate(chunks):
                    if ch['date'] and (best is None or ch['date'] > best):
                        best, ctx_idx = ch['date'], i
                if ctx_idx is None:
                    ctx_idx = next((i for i, ch in enumerate(chunks) if ch['title']), 0)
            rows = []
            heads = None
            fname = os.path.splitext(os.path.basename(fp))[0]
            for i, ch in enumerate(chunks):
                title = _clean_head(ch['title'] or fname)
                body = ch['body']
                k = 'context' if i == ctx_idx else kind
                m = _ISSUE.search(title + '\n' + body)
                issue = '#' + m.group(1) if m else None
                source = f'{fp}:{ch["line"]}'
                # 해시는 원래 제목으로(9절 1 이전에 가져온 행 · retitle 한 행과 같은 해시 → 다시 돌려도 중복 없음)
                h = hashlib.sha1(f'{path}\n{source}\n{title}\n{body}'.encode()).hexdigest()
                shown = title
                if ch['title'] and k in RETITLE_KINDS and is_generic_title(title):
                    if heads is None:
                        heads = md_heads(text.split('\n'))
                    shown = contextual_title(heads, ch['line'], ch['level'], title, body, fname)
                # 12절 1: 넣는 글은 비밀값을 가린 뒤(해시는 위의 원래 글 기준 그대로 — 다시 가져와도 중복 없음)
                rows.append((path, k, 'active', redacted(shown), redacted(body), issue, ch['date'], source, h))
                st['items'] += 1
                st['dated'] += 1 if ch['date'] else 0
                st['by_kind'][k] = st['by_kind'].get(k, 0) + 1
            if dry_run:
                continue
            with conn.cursor() as c:
                ins = psycopg2.extras.execute_values(
                    c,
                    """insert into mem.items(path, kind, status, title, body, issue, happened_on, source, hash)
                       values %s on conflict (hash) do nothing returning id, kind""",
                    rows, template='(%s::ltree, %s, %s, %s, %s, %s, %s, %s, %s)', page_size=500,
                    fetch=True)
                st['new'] += len(ins)
                for iid, k in ins:
                    if k == 'context':
                        st['contexts'] += 1
                        # 같은 파일에서 전에 가져온 context 만 밀어낸다(훅이 넣은 context 는 건드리지 않음)
                        c.execute("""update mem.items set status = 'superseded', superseded_by = %s,
                                            updated_at = now()
                                     where path = %s::ltree and kind = 'context' and status = 'active'
                                       and id <> %s and source like %s""",
                                  (iid, path, iid, fp.replace('\\', '\\\\').replace('%', '\\%')
                                   .replace('_', '\\_') + ':%'))
            conn.commit()
    return st


# ---------------------------------------------------------------- 일반 제목 고쳐 쓰기 (9절 1)

RETITLE_KINDS = ('history', 'raw', 'summary')
RETITLE_MAX = 150
GENERIC_MAX_LEN = 6        # 앞 기호 · 번호를 뗀 제목이 이 글자 수(공백 포함) 이하면 일반 머리말로 본다
# 6자를 넘어도 일반 머리말인 것(세션 저장본에서 자주 나온 꼴). 비교는 _title_core 로 줄인 꼴끼리
GENERIC_TITLES = (
    '한 일', '남은 것', '다음', '현상', '확인', '결정', '흐름', '학습된 규칙', '미해결 / 다음', '작업 요약',
    'Claude 판단 기록', 'Claude 판단 과정', '핵심 교훈', '무엇을 했나', '사용자 원문', '주요 작업', '결정과 근거',
    '결정과 이유', '세션 컨텍스트', '사용자 피드백', '주요 의사 결정', '실작업 결과', '실작업 분석', '작업 내용',
    '핵심 결정', '세션 정보', '작업 배경', '작업 개요', '결정 기록', '다음 작업', '작업 방식 메모',
    '오류와 고친 방법', '실측값과 근거', '작업 흐름', '세션 흐름', '작업 목표', '한 줄 요약', '작업 과정',
    '구현 내용', '판단 기록', '사용자 지적', '파일 변경', '실수와 교훈', '세션 파일 구조', '필요한 작업',
    '대화 흐름', '시행착오 & 교훈', '지킬 원칙', '설계 결정', '세션 저장', '사용자가 정한 것',
    '추가로 필요한 작업', '주요 진행', '지적 받은 점', '학습 포인트', '검증 결과', '일감 처리', '일감 작성 경과',
    '이슈 트래커', '이슈 반영', '배포·검증', '판단 · 교훈', '결정 · 교훈', '결정 · 사실', '다음 세션',
    '수행 작업', '주요 결정사항', '관련 일감', '현재 상태', '다음 작업', '남은 일', '배운 점', '교훈',
)
_LEAD_SYM_RE = re.compile(r'^[^0-9A-Za-z가-힣]+')
_TAIL_PAREN_RE = re.compile(r'\s*[(（][^()（）]*[)）]\s*$')


def _clean_head(t):
    """md 제목 → 항목 제목(import 와 같은 정리: ** 빼고 한 줄, 200자)."""
    return clip(one_line((t or '').replace('**', '')), 200)


def _title_core(t):
    """일반 머리말 판단용 핵심: 끝 괄호 하나 · 앞 기호/이모지 · 앞 번호(2. ①) 를 떼고 한글 · 영숫자만, 소문자."""
    s = _TAIL_PAREN_RE.sub('', one_line(t))
    s = _HEAD_NUM_RE.sub('', _LEAD_SYM_RE.sub('', s))
    return re.sub(r'[^0-9A-Za-z가-힣]+', '', s).lower()


_GENERIC_KEYS = {_title_core(x) for x in GENERIC_TITLES}


def is_generic_title(t):
    """「현상」「2. 한 일」「🎯 목적」「결정 (사용자)」처럼 그 자체로는 무엇인지 모르는 머리말인가.

    앞 기호 · 이모지 · 번호를 뗀 제목이 GENERIC_MAX_LEN 자(공백 포함) 이하, 또는 핵심이 GENERIC_TITLES 의 하나,
    또는 핵심이 비었을 때(기호 · 괄호뿐).
    """
    s = _HEAD_NUM_RE.sub('', _LEAD_SYM_RE.sub('', one_line(t))).strip()
    core = _title_core(t)
    return len(s) <= GENERIC_MAX_LEN or not core or core in _GENERIC_KEYS


def md_heads(lines):
    """[(줄(1부터), 수준, 글)] — #·##·### 제목만, ``` 안은 뺀다(parse_md 와 같은 기준)."""
    out, fence = [], False
    for i, ln in enumerate(lines, 1):
        if _FENCE_RE.match(ln):
            fence = not fence
            continue
        if fence:
            continue
        m = _HEAD_RE.match(ln)
        if m:
            out.append((i, len(m.group(1)), m.group(2).strip()))
    return out


def contextual_title(heads, line, level, title, body=None, fname=None):
    """일반 머리말 제목 → 「상위 제목 · 원래 제목 [#일감]」(≤ RETITLE_MAX). 9절 1.

    상위 제목: line 위로 수준이 더 낮은(#이 적은) 가장 가까운 제목. 그것도 일반 머리말이면 그 위 하나 더
    (「조상 · 부모 · 원래」). 상위 제목이 없으면 파일 이름(fname). 일감은 본문 첫 #\\d{5}(이미 제목에 있으면 안 붙임).
    """
    parents, need = [], level
    for ln, lv, tx in reversed(heads):
        if ln >= line or lv >= need:
            continue
        parents.append(_clean_head(tx))
        need = lv
        if len(parents) >= 2 or need <= 1:
            break
    if not parents:
        if not fname:
            return title
        parents = [fname]
    use = [parents[0]]
    if len(parents) > 1 and is_generic_title(parents[0]):
        use = [parents[1], parents[0]]
    prefix = ' · '.join(use)
    iss = issue_in(body)
    tail = f' [{iss}]' if iss and iss not in prefix + title else ''
    rest = f' · {title}{tail}'
    if len(prefix) + len(rest) > RETITLE_MAX:
        prefix = clip(prefix, max(RETITLE_MAX - len(rest), 10))
    return clip(prefix + rest, RETITLE_MAX)


def _md_file_heads(fp, cache):
    """파일 → (heads, {줄: (수준, 글)}, 파일 이름, {줄: 그 절 본문(import 와 같은 자르기)}) 또는 None(못 읽음)."""
    if fp in cache:
        return cache[fp]
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            text = f.read().replace('\x00', '')
    except OSError:
        cache[fp] = None
        return None
    heads = md_heads(text.split('\n'))
    bodies = {ch['line']: ch['body'] for ch in parse_md(text, _dt.date.today().year) if ch['title']}
    cache[fp] = (heads, {ln: (lv, tx) for ln, lv, tx in heads}, os.path.splitext(os.path.basename(fp))[0], bodies)
    return cache[fp]


RETITLE_BODY_READ = 50000  # retitle 이 읽는 본문 앞 글자 수


RETITLE_BODY_SIM = 0.9     # 가져온 뒤 그 절을 조금 고친 것(몇 글자 덧붙임)은 같은 절로 본다
RETITLE_BODY_SIM_MIN = 80  # … 단 두 본문이 이 글자 수 이상일 때만(짧은 본문은 완전히 같아야)


def _same_body(stored, now):
    """DB 본문과 지금 파일의 그 절 본문(import 와 같은 자르기)이 같은 절인가. 공백 차이는 무시하고, 둘 다
    RETITLE_BODY_SIM_MIN 자 이상이면 difflib 유사도 RETITLE_BODY_SIM 이상도 같다고 본다(조금 고친 절).
    본문을 RETITLE_BODY_READ 자에서 잘라 읽은 경우는 지금 본문도 같은 길이로 잘라 견준다."""
    stored, now = stored or '', now or ''
    if len(stored) >= RETITLE_BODY_READ:
        now = now[:len(stored)]
    a = re.sub(r'\s+', ' ', stored).strip()
    b = re.sub(r'\s+', ' ', now).strip()
    if a == b:
        return True
    if min(len(a), len(b)) < RETITLE_BODY_SIM_MIN:
        return False
    sm = difflib.SequenceMatcher(None, a[:4000], b[:4000], autojunk=False)
    return sm.real_quick_ratio() >= RETITLE_BODY_SIM and sm.quick_ratio() >= RETITLE_BODY_SIM \
        and sm.ratio() >= RETITLE_BODY_SIM


def retitle(conn, path=None, dry_run=False, sample=10):
    """history · raw · summary 중 일반 머리말 제목을 「상위 제목 · 원래 제목 [#일감]」으로(모델 없이 · 멱등).

    출처 '파일:줄' 의 그 줄이 지금도 같은 제목일 때만 고친다(이미 고친 행 · 파일이 바뀐 행은 건너뜀 → 멱등).
    title 만 바꾼다(hash · updated_at 은 그대로). path 를 주면 그 아래(<@)만.
    반환 dict: total · generic · changed · by_kind{kind: [일반, 바꿈]} · no_file · mismatch · sample[(id, kind, 옛, 새)]
    """
    where, params = ['kind = any(%s)', r"source ~ '\.md:[0-9]+$'"], [list(RETITLE_KINDS)]
    if path:
        where.append('path <@ %s::ltree')
        params.append(path)
    with conn.cursor() as c:
        c.execute(f"""select id, kind, title, left(coalesce(body, ''), {RETITLE_BODY_READ}), source from mem.items
                      where {' and '.join(where)} order by id""", params)
        rows = c.fetchall()
    conn.rollback()
    st = {'total': len(rows), 'generic': 0, 'changed': 0, 'by_kind': {}, 'no_file': 0, 'mismatch': 0, 'sample': []}
    cache, updates = {}, []
    for iid, kind, title, body, src in rows:
        if not is_generic_title(title):
            continue
        st['generic'] += 1
        bk = st['by_kind'].setdefault(kind, [0, 0])
        bk[0] += 1
        fp, ln = source_file(src)
        info = _md_file_heads(fp, cache) if fp else None
        if info is None:
            st['no_file'] += 1
            continue
        heads, byline, fname, bodies = info
        h = byline.get(ln)
        # 제목만 보면 파일이 바뀌어 같은 줄에 같은 이름의 일반 머리말(「### 결정」 등)이 온 경우를 못 가른다 → 본문도 대조
        # DB 본문은 가려져 들어갔을 수 있다(12절 1) — 지금 파일 본문도 가린 뒤 견준다
        if not h or _clean_head(h[1]) != title or not _same_body(body, redacted(bodies.get(ln, ''))):
            st['mismatch'] += 1
            continue
        new = redacted(contextual_title(heads, ln, h[0], title, body, fname))   # 12절 1: 상위 제목의 비밀값도 가림
        if new == title:
            continue
        updates.append((iid, new, title))
        st['changed'] += 1
        bk[1] += 1
        if len(st['sample']) < sample:
            st['sample'].append((iid, kind, title, new))
    if dry_run or not updates:
        return st
    with conn.cursor() as c:
        for i in range(0, len(updates), 500):
            psycopg2.extras.execute_values(
                c, """update mem.items i set title = v.t from (values %s) v(id, t, o)
                      where i.id = v.id and i.title = v.o""",
                updates[i:i + 500], template='(%s, %s, %s)')
    conn.commit()
    return st


# ---------------------------------------------------------------- 열린 할 일 중복 정리 (9절 5)

DEDUPE_SIM = 0.6


def _bigrams(s):
    s = re.sub(r'^\(오래됨\)\s*', '', one_line(s))
    s = re.sub(r'[^0-9a-z가-힣]+', '', s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


def title_sim(a, b):
    """제목 문자 2-gram 유사도(Dice: 2|A∩B| / (|A|+|B|)). 공백 · 기호 · 「(오래됨)」 머리는 뺀다."""
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return 2.0 * len(A & B) / (len(A) + len(B))


def todo_issue_key(issue, title):
    """할 일의 일감 열쇠: issue 칸, 없으면 제목의 첫 #5자리(add 는 제목에서 issue 를 뽑지 않으므로), 둘 다 없으면 ''."""
    return (issue or issue_in(title) or '').strip()


def dedupe_todos(conn, path=None, dry_run=False, threshold=DEDUPE_SIM):
    """같은 path · 같은 일감(또는 둘 다 없음) · 제목 2-gram 유사도 ≥ threshold 인 open todo 를 합친다.

    일감은 issue 칸, 비었으면 제목의 #번호(todo_issue_key). 같은 묶음 안에서도 두 제목에 든 일감 번호가
    서로 겹치지 않으면 합치지 않는다.

    최신 것부터 보며 앞서 남긴 것(더 새것) 중 가장 비슷한 것에 붙인다 — 오래된 쪽은 superseded
    (superseded_by 새것), 새 쪽 본문에 「합침 #옛id」 한 줄(이미 있으면 안 붙임). path 를 주면 그 아래(<@)만.
    반환 [(옛 행, 새 행, 유사도)] — 행: (id, path, issue, title, happened_on, created_at)
    """
    where, params = ["kind = 'todo'", "status = 'open'"], []
    if path:
        where.append('path <@ %s::ltree')
        params.append(path)
    with conn.cursor() as c:
        c.execute(f"""select id, path::text, issue, title, happened_on, created_at from mem.items
                      where {' and '.join(where)}""", params)
        rows = c.fetchall()
    conn.rollback()
    groups = {}
    for r in rows:
        groups.setdefault((r[1], todo_issue_key(r[2], r[3])), []).append(r)
    pairs = []
    for key in sorted(groups):
        g = sorted(groups[key], key=lambda r: (r[4] or _dt.date.min, r[5], r[0]), reverse=True)
        keep = []
        for r in g:
            best = None
            ri = _issues_of(r[3])
            for s in keep:
                si = _issues_of(s[3])
                if ri and si and not (ri & si):     # 제목에 든 일감 번호가 서로 다르면 합치지 않는다
                    continue
                sim = title_sim(r[3], s[3])
                if sim >= threshold and (best is None or sim > best[0]):
                    best = (sim, s)
            if best:
                pairs.append((r, best[1], best[0]))
            else:
                keep.append(r)
    if dry_run or not pairs:
        return pairs
    with conn.cursor() as c:
        for old, new, _sim in pairs:
            c.execute("""update mem.items set status = 'superseded', superseded_by = %s, updated_at = now()
                         where id = %s and status = 'open'""", (new[0], old[0]))
            line = f'합침 #{old[0]} ({clip(one_line(old[3]), 80)})'
            c.execute("""update mem.items set body = case when coalesce(body, '') = '' then %s
                                                       else body || E'\\n' || %s end, updated_at = now()
                         where id = %s and coalesce(body, '') !~ %s""",
                      (line, line, new[0], rf'(^|\n)합침 #{old[0]}([^0-9]|$)'))
    conn.commit()
    return pairs


# ---------------------------------------------------------------- 기존 기록 토픽 채우기 (8절 7)

_HIST_NAME_RE = re.compile(r'HISTORY_([A-Za-z0-9][A-Za-z0-9-]*)')
_SRC_LINE_RE = re.compile(r'^(?:migrate:)?(.+?\.md):(\d+)$')
_SUM_HEAD_RE = re.compile(r'^#{2,3}\s')


def source_file(src):
    """'파일:줄' 출처 → (절대 경로, 줄). 상대 경로('migrate:proj/…')는 워크스페이스 기준. md 줄 출처가 아니면 (None, None)."""
    m = _SRC_LINE_RE.match(src or '')
    if not m:
        return None, None
    f = m.group(1)
    return (f if f.startswith('/') else os.path.join(WS, f)), int(m.group(2))


def _heading_index(fp, cache):
    """파일 → 줄마다(1부터) 그 줄에서 위로 가장 가까운 ##/### 제목 글(없으면 ''). ``` 안은 제목이 아니다."""
    if fp in cache:
        return cache[fp]
    idx = ['']
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            lines = f.read().split('\n')
    except OSError:
        cache[fp] = None
        return None
    cur, fence = '', False
    for ln in lines:
        if _FENCE_RE.match(ln):
            fence = not fence
        elif not fence and _SUM_HEAD_RE.match(ln):
            cur = ln.lstrip('#').strip()
        idx.append(cur)
    cache[fp] = idx
    return idx


def _topic_patterns(rows):
    """제목 글에서 사전 이름 · 별칭을 찾는 [(정식 이름, 찾기 함수)]. 영문은 앞뒤가 영숫자가 아닐 때만(ops ≠ devops),
    한글이 든 것은 공백을 무시한 부분 일치(「메인 어카운트」 = 「메인어카운트」)."""
    pats = []
    for _p, name, aliases, _d in rows:
        for k in [name] + list(aliases or []):
            k = norm_topic(k)
            if not k:
                continue
            if re.fullmatch(r'[0-9a-z _.-]+', k):
                rx = re.compile(r'(?<![0-9a-z])' + r'\s*'.join(re.escape(w) for w in k.split()) + r'(?![0-9a-z])')
                pats.append((name, lambda h, hn, rx=rx: bool(rx.search(h))))
            else:
                kn = re.sub(r'\s+', '', k)
                pats.append((name, lambda h, hn, kn=kn: kn in hn))
    return pats


def topics_in_heading(head, rows, pats=None):
    """제목 글 안에 나오는 사전 이름 · 별칭의 정식 이름 전부(사전 순서)."""
    pats = _topic_patterns(rows) if pats is None else pats
    h = (head or '').lower()
    hn = re.sub(r'\s+', '', h)
    out = []
    for name, f in pats:
        if name not in out and f(h, hn):
            out.append(name)
    return out


def backfill_topics(conn, path=None, dry_run=False, batch=500):
    """topics 가 빈 항목에 토픽 채우기(모델 없이 · 멱등 — 빈 것만 본다). path 를 주면 그 아래(<@)만.

    규칙(순서대로, 앞 규칙에 걸리면 뒤는 보지 않는다):
      1) 출처에 HISTORY_<이름>(…_DETAILS 포함) → 그 이름(그 항목 path 의 사전으로 풂)
      2) 출처가 SESSION_SUMMARY.md:줄 → 원본 파일에서 그 줄 위로 가장 가까운 ##/### 제목 안의 사전 이름 · 별칭 전부.
         제목 훑기는 그 항목에 가장 가까운 사전(가장 깊은 path) 하나만 쓴다 — ws.proj 항목 제목의 「세션」「도구」가
         조상 ws 사전(session · tools)으로 잘못 붙지 않게
      3) 그 밖 → 본문의 HISTORY_<이름> 전부
    사전에 없는 이름은 버린다. updated_at 은 건드리지 않는다(트랙 활동 시각이 바뀌지 않게).
    반환 dict: total · filled · by_kind{kind: [대상, 채움]} · by_src{'HISTORY'|'SESSION_SUMMARY'|'그 밖': [대상, 채움]} ·
              detail{(path, kind, 출처 종류): [대상, 채움]} · sample[(id, topics)] (앞 몇 건)
    """
    where = ["topics = '{}'"]
    params = []
    if path:
        where.append('path <@ %s::ltree')
        params.append(path)
    with conn.cursor() as c:
        c.execute(f"""select id, path::text, kind, source,
                             case when coalesce(source, '') !~ 'HISTORY_|SESSION_SUMMARY\\.md:'
                                       and body ~ 'HISTORY_'
                                  then (select array_agg(distinct m[1]) from
                                        regexp_matches(body, 'HISTORY_([A-Za-z0-9][A-Za-z0-9-]*)', 'g') m)
                             end
                        from mem.items where {' and '.join(where)} order by id""", params)
        items = c.fetchall()
    st = {'total': 0, 'filled': 0, 'by_kind': {}, 'by_src': {}, 'detail': {}, 'sample': []}
    dict_cache, pat_cache, head_cache = {}, {}, {}
    updates = []
    for iid, ipath, kind, src, body_names in items:
        if ipath not in dict_cache:
            dict_cache[ipath] = topic_rows(conn, ipath)
        rows = dict_cache[ipath]
        lk = _topic_lookup(rows)
        names, cls = [], '그 밖'
        hm = _HIST_NAME_RE.findall(src or '')
        if hm:
            cls = 'HISTORY'
            names = [lk[_topic_key(x)] for x in hm if _topic_key(x) in lk]
        elif re.search(r'SESSION_SUMMARY\.md:\d+$', src or ''):
            cls = 'SESSION_SUMMARY'
            fp, ln = source_file(src)
            idx = _heading_index(fp, head_cache) if fp else None
            if idx and 0 < ln < len(idx):
                if ipath not in pat_cache:
                    pat_cache[ipath] = _topic_patterns([r for r in rows if r[0] == rows[0][0]] if rows else [])
                names = topics_in_heading(idx[ln], None, pat_cache[ipath])
        elif body_names:
            names = [lk[_topic_key(x)] for x in body_names if _topic_key(x) in lk]
        names = list(dict.fromkeys(names))
        st['total'] += 1
        for key, d in ((kind, st['by_kind']), (cls, st['by_src']), ((ipath, kind, cls), st['detail'])):
            v = d.setdefault(key, [0, 0])
            v[0] += 1
            v[1] += 1 if names else 0
        if names:
            st['filled'] += 1
            updates.append((iid, names))
            if len(st['sample']) < 5:
                st['sample'].append((iid, names))
    conn.rollback()
    if dry_run or not updates:
        return st
    with conn.cursor() as c:
        for i in range(0, len(updates), batch):
            psycopg2.extras.execute_values(
                c, """update mem.items i set topics = v.t from (values %s) v(id, t)
                      where i.id = v.id and i.topics = '{}'""",
                updates[i:i + batch], template='(%s, %s::text[])')
    conn.commit()
    return st


# ---------------------------------------------------------------- backup · health

def backup(conn):
    """pg_dump -Fc → backup/claude_mem-YYYYMMDD-HHMMSS-<pid>.dump, 14개 넘으면 오래된 것 지움.

    반환 (파일, 크기, 지운 수). 이름에 초와 pid 를 넣어 같은 분 · 같은 초에 두 번 돌아도 겹치지 않는다.
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    out = os.path.join(BACKUP_DIR, f'claude_mem-{_dt.datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.dump')
    part = out + '.part'
    try:
        r = subprocess.run(['pg_dump', '-Fc', '-d', full_dsn(), '-f', part],
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise MemdbError(f'pg_dump 실패: {_first_line(e)}')
    if r.returncode != 0:
        try:
            os.remove(part)
        except OSError:
            pass
        raise MemdbError(f'pg_dump 실패(rc={r.returncode}): {_first_line(r.stderr)}')
    try:
        os.replace(part, out)
    except OSError as e:
        try:
            os.remove(part)
        except OSError:
            pass
        raise MemdbError(f'백업 파일 옮기기 실패: {_first_line(e)}')

    def _mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0

    # 옛 이름(…-HHMM.dump)과 새 이름(…-HHMMSS-pid.dump)이 섞여도 순서가 맞게 수정 시각으로 정렬
    dumps = sorted(glob.glob(os.path.join(BACKUP_DIR, 'claude_mem-*.dump')), key=lambda p: (_mtime(p), p))
    removed = 0
    for old in dumps[:-BACKUP_KEEP]:
        try:
            os.remove(old)
            removed += 1
        except OSError:
            pass
    meta_set(conn, 'last_backup', _dt.datetime.now().astimezone().isoformat(timespec='seconds'))
    return out, os.path.getsize(out), removed


def _age(ts):
    if not ts:
        return ''
    try:
        t = _dt.datetime.fromisoformat(ts) if isinstance(ts, str) else ts
        h = (_dt.datetime.now(t.tzinfo) - t).total_seconds() / 3600
    except ValueError:
        return ''
    return f'{h:.1f}시간 전'


def health_lines():
    """반환 (줄 목록, PG 가 떠 있나). PG 를 띄우지는 않는다."""
    try:
        conn = connect(autostart=False, connect_timeout=2)
    except MemdbError as e:
        return [f'PG: 접속 안 됨 — {e} ({dsn_label()}' + (f' · 기동: bash {PG_START}' if PG_START else '') + ')'], False
    lines = []
    try:
        with conn.cursor() as c:
            c.execute('show server_version')
            ver = c.fetchone()[0]
            c.execute("select count(*) from mem.items")
            n_items = c.fetchone()[0]
        lines.append(f'PG: 접속 됨 ({ver}, {dsn_label()}) · 항목 {n_items}')
        b = meta_get(conn, 'last_backup')
        nd = len(glob.glob(os.path.join(BACKUP_DIR, 'claude_mem-*.dump')))
        if b and b[0]:
            age = _age(b[0])
            warn = ''
            try:
                if (_dt.datetime.now().astimezone() - _dt.datetime.fromisoformat(b[0])).total_seconds() > 86400:
                    warn = ' — 24시간 넘음'
            except ValueError:
                pass
            lines.append(f'백업: 마지막 {b[0][:16].replace("T", " ")} ({age}){warn} · 파일 {nd}개')
        else:
            lines.append(f'백업: 기록 없음 · 파일 {nd}개')
        e = meta_get(conn, 'last_extract')
        lines.append(f'추출: 마지막 {e[0]} ({_age(e[0])})' if e and e[0] else '추출: 기록 없음')
        with conn.cursor() as c:
            c.execute("""select count(*) filter (where ok is false),
                                count(*),
                                max(at),
                                (select at::text || ' ' || coalesce(event, '') || ' ' || coalesce(note, '')
                                   from mem.hook_events where ok is false order by at desc limit 1)
                         from mem.hook_events where at > now() - interval '24 hours'""")
            bad, total, last, last_bad = c.fetchone()
        if total:
            s = f'훅: 24시간 {total}건 · 오류 {bad}건 · 마지막 {last:%m-%d %H:%M}'
            if last_bad:
                s += ' · 최근 오류 ' + clip(one_line(last_bad), 80)
            lines.append(s)
        else:
            lines.append('훅: 24시간 기록 없음')
        le = meta_get(conn, 'last_error')
        if le and le[0]:
            lines.append(f'마지막 오류: {le[1]:%m-%d %H:%M} {clip(one_line(le[0]), 100)}')
        try:                                   # 13절 5 (0.8.1): 배달원 박동 · 안 배달된 일
            lines.append(dispatch_health(conn))
        except psycopg2.Error as e:
            conn.rollback()
            lines.append(f'배달원: 점검 실패 — {_first_line(e)}')
    finally:
        conn.close()
    return lines, True
