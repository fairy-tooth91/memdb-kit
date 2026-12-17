"""memdb 설정 — 설정 파일 하나 + 환경 변수. 표준 라이브러리만 쓴다(훅이 DB 모듈보다 먼저 읽는다).

찾는 순서(앞이 이긴다): 환경 변수 → 설정 파일 → 기본값.

- MEMDB_HOME   memdb 가 사는 폴더(bin · lib · hooks · conf · log · backup). 기본: 이 파일(lib/)의 한 단계 위
- MEMDB_CONF   설정 파일. 기본: $MEMDB_HOME/conf/memdb.conf

설정 파일 꼴(셸 변수와 비슷하게, 한 줄에 하나):

    # 주석
    MEMDB_DSN=host=/var/run/postgresql dbname=claude_mem
    MEMDB_WORKSPACE=~/Workspace

값 앞뒤의 따옴표 한 쌍은 뗀다. `~` 와 `$HOME` · `${HOME}` 은 펼친다. 키 목록은 KEYS.
"""

import os
import re

KIT_HOME = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

# 키 → (기본값, 설명). 기본값의 {home} 은 MEMDB_HOME 으로 바뀐다
KEYS = {
    'MEMDB_DSN': ('dbname=claude_mem',
                  'libpq 접속 문자열(DSN). 소켓: "host=/var/run/postgresql dbname=claude_mem", '
                  'TCP: "host=devbox port=5432 dbname=claude_mem user=me" (비밀번호는 ~/.pgpass 권장)'),
    'MEMDB_PGHOST': ('', 'DSN 의 host 를 덮어쓴다(소켓 폴더 또는 호스트 이름). 비우면 DSN 그대로'),
    'MEMDB_DBNAME': ('', 'DSN 의 dbname 을 덮어쓴다. 비우면 DSN 그대로'),
    'MEMDB_WORKSPACE': ('~/Workspace', '워크스페이스 최상위 폴더 — 이 폴더가 path 접두어(MEMDB_WS_LABEL)가 된다'),
    'MEMDB_WS_LABEL': ('ws', '워크스페이스 최상위 폴더의 ltree 라벨'),
    'MEMDB_ROOTS_FILE': ('{home}/conf/memdb_roots', '범위 파일(기록 · 주입 대상 폴더 목록)'),
    'MEMDB_TOPICS_FILE': ('{home}/conf/topics.json', '`memdb topic seed` 가 읽는 토픽 씨앗 파일(JSON)'),
    'MEMDB_INJECT': ('1', '1 이면 범위 안 세션에 상태 · 관련 항목 · 알림을 주입, 0 이면 기록만'),
    'MEMDB_PG_START': ('', '(선택) DB 에 못 붙을 때 한 번 부를 기동 스크립트. 비우면 띄우지 않는다'),
    'MEMDB_BACKUP_DIR': ('{home}/backup', '`memdb backup`(pg_dump) 파일을 둘 폴더'),
    'MEMDB_BACKUP_KEEP': ('14', '남길 백업 파일 수'),
    'MEMDB_LOG_DIR': ('{home}/log', '훅 오류 로그(hook-errors.log) 폴더'),
    'MEMDB_PYTHON': ('', 'bin/memdb 를 돌릴 python(3.8+ · psycopg2). PATH 의 python3 가 맞지 않을 때 install.sh 가 적는다'),
    'MEMDB_NOISE_PREFIXES': ('', '(선택) 이 글로 시작하는 사람 입력은 다른 훅이 넣은 것으로 보고 원문 추출 · 선주입에서 '
                                 '뺀다. | 로 나눈다(예: "[자동 저장]|[알림]")'),
    'MEMDB_META_HUMAN': ('', '(선택) isMeta 로 오는 입력 중 사람 입력으로 기록할 것. telegram = 텔레그램 채널 플러그인 입력'
                             '(<channel source="plugin:telegram…"> 로 시작). 비우면 isMeta 는 모두 뺀다(기본)'),
    # 0.8.x 세션 간 일 시키기(task) — 다른 기기 · 배달원
    'MEMDB_TRANSPORT_FILE': ('{home}/conf/transport',
                             '받는 path 접두 → 전송 방식 파일(줄마다 "path접두 db|rc [SendMessage 주소]"). '
                             '없으면 이 DB 에 세션 기록이 있거나 범위 안인 path 만 db'),
    'MEMDB_WAKE_TARGETS': ('{home}/conf/wake_targets',
                           '배달원(memdb dispatch)이 깨울 곳 파일(줄마다 "path 깨울곳" — 깨울곳은 MEMDB_WAKE_CMD 의 {target})'),
    'MEMDB_WAKE_CMD': ('', '배달원이 쉬는 방에 한 줄을 넣는 명령 틀. {path} {target} {text} 를 셸 인용해 채운다'
                           '(예: "tmux send-keys -t {target} -l {text} && tmux send-keys -t {target} Enter"). '
                           '비우면 깨우지 않고 쌓기만'),
    'MEMDB_CC_SOCKS': ('/tmp/cc-socks', 'Claude Code 내장 SendMessage 소켓 폴더(주소 uds:<여기>/<pid>.sock)'),
}

_LINE_RE = re.compile(r'^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$')


def home():
    return os.path.realpath(os.path.expanduser(os.environ.get('MEMDB_HOME') or KIT_HOME))


def conf_path():
    return os.environ.get('MEMDB_CONF') or os.path.join(home(), 'conf', 'memdb.conf')


def expand(v):
    """~ · $HOME · ${HOME} 펼치기(다른 변수는 그대로)."""
    h = os.path.expanduser('~')
    v = v.replace('${HOME}', h)
    v = re.sub(r'\$HOME(?![A-Za-z0-9_])', h.replace('\\', '\\\\'), v)
    if v.startswith('~'):
        v = os.path.expanduser(v)
    return v


def read_file(fp=None):
    """설정 파일 → {키: 값}. 없거나 못 읽으면 {}."""
    fp = fp or conf_path()
    out = {}
    try:
        with open(fp, encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for ln in lines:
        if not ln.strip() or ln.lstrip().startswith('#'):
            continue
        m = _LINE_RE.match(ln)
        if not m:
            continue
        v = m.group(2)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
            v = v[1:-1]
        out[m.group(1)] = v
    return out


_cache = {}


def get(key, default=None):
    """환경 변수(비어 있지 않으면) → 설정 파일 → KEYS 기본값 → default."""
    v = os.environ.get(key)
    if v:
        return expand(v)
    if 'file' not in _cache:
        _cache['file'] = read_file()
    v = _cache['file'].get(key)
    if v is None:
        v = KEYS[key][0] if key in KEYS else default
    if v is None:
        return None
    return expand(v.replace('{home}', home()))


def reload():
    _cache.clear()
