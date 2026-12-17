"""memdb 설치 · 되돌리기 — install.sh · uninstall.sh 가 부른다(직접 불러도 된다). python3.8+ · psycopg2.

    python3 lib/memdb_install.py install   [--dry-run] [--home DIR] [--dsn DSN] [--workspace DIR] [--settings FILE]
                                           [--write-claude-md] [--claude-md FILE] [--python PY] [--no-db]
    python3 lib/memdb_install.py uninstall [--dry-run] [--home DIR] [--settings FILE] [--drop-db] [--yes]

install 순서: 사전 점검 → (--home 이 이 폴더와 다르면) 파일 복사 → 설정(conf/memdb.conf · conf/memdb_roots) →
DB · 스키마(멱등) → settings.json 에 훅 6개(백업 뒤 병합, 있으면 그대로, 다른 훅 보존) → CLAUDE.md 규칙 조각 출력
(--write-claude-md 일 때만 덧붙임) → memdb health.
uninstall: settings.json 에서 이 memdb 의 훅만 뺀다(백업 뒤). DB 는 --drop-db 일 때만 지운다. 파일은 지우지 않는다.
"""

import argparse
import datetime as _dt
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

KIT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(KIT, 'lib'))
import memdb_config as cfg  # noqa: E402

EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop', 'PreCompact', 'PostCompact', 'SessionEnd')
ASYNC_EVENTS = ('Stop',)          # 응답 끝 추출은 응답을 늦추지 않게 비동기로
HOOK_TIMEOUT = 5
PY_MIN = (3, 8)
PG_MIN = 140000
EXTENSIONS = ('ltree', 'pg_trgm')
COPY_ITEMS = ('bin', 'lib', 'hooks', 'sql', 'docs', 'claude-md', 'README.md', 'install.sh', 'uninstall.sh')
CLAUDE_MD_BEGIN = '<!-- memdb-kit:begin -->'
CLAUDE_MD_END = '<!-- memdb-kit:end -->'
BAK_TAG = '.memdb-bak-'


class InstallError(Exception):
    pass


def say(msg=''):
    print(msg, flush=True)


def now_tag():
    return _dt.datetime.now().strftime('%Y%m%d-%H%M%S')


# ---------------------------------------------------------------- 사전 점검

def check_python():
    ok = sys.version_info >= PY_MIN
    v = '.'.join(map(str, sys.version_info[:3]))
    try:
        import psycopg2  # noqa: F401
        pg = f'psycopg2 {psycopg2.__version__.split()[0]}'
    except ImportError:
        pg = None
    return [('python ≥ 3.8', ok, f'{sys.executable} {v}'), ('psycopg2', pg is not None, pg or '없음 — pip install psycopg2-binary')]


def _maint_dsn(dsn):
    import psycopg2.extensions
    return psycopg2.extensions.make_dsn(dsn, dbname='postgres')


def _dbname(dsn):
    import psycopg2.extensions
    d = psycopg2.extensions.parse_dsn(dsn)
    return d.get('dbname') or os.environ.get('PGDATABASE') or d.get('user') or os.environ.get('PGUSER') or \
        __import__('getpass').getuser()


def check_server(dsn):
    """반환 (점검 줄 목록, DB 가 있나). 접속이 안 되면 InstallError."""
    import psycopg2
    lines, exists, conn = [], True, None
    try:
        conn = psycopg2.connect(dsn, connect_timeout=5)
    except psycopg2.OperationalError as e:
        msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        if 'does not exist' not in msg and '존재하지 않' not in msg:
            raise InstallError(f'PostgreSQL 접속 실패: {msg} (DSN: {redact(dsn)})')
        exists = False
        try:
            conn = psycopg2.connect(_maint_dsn(dsn), connect_timeout=5)
        except psycopg2.OperationalError as e2:
            raise InstallError(f'DB 가 없고 관리 DB(postgres)에도 못 붙음: {str(e2).strip().splitlines()[0]}')
    try:
        with conn.cursor() as c:
            c.execute('show server_version_num')
            num = int(c.fetchone()[0])
            c.execute('show server_version')
            ver = c.fetchone()[0]
            c.execute('select name from pg_available_extensions where name = any(%s)', (list(EXTENSIONS),))
            have = {r[0] for r in c.fetchall()}
            if not exists:
                c.execute('select rolcreatedb or rolsuper from pg_roles where rolname = current_user')
                r = c.fetchone()
                can_create = bool(r and r[0])
    finally:
        conn.close()
    lines.append(('PostgreSQL ≥ 14', num >= PG_MIN, ver))
    for x in EXTENSIONS:
        lines.append((f'확장 {x}', x in have, '설치 가능' if x in have else '없음 — postgresql-contrib 설치 필요'))
    if not exists:
        lines.append(('DB 만들 권한(CREATEDB)', can_create, _dbname(dsn) + ' 없음 → 만든다' if can_create
                      else _dbname(dsn) + ' 없음, 이 역할은 만들 수 없음 — 관리자가 만들어 주거나 권한 필요'))
    return lines, exists


def redact(dsn):
    return re.sub(r'(password\s*=\s*)(\'[^\']*\'|\S+)', r'\1***', dsn or '')


# ---------------------------------------------------------------- 파일 · 설정

def copy_tree(src, home, dry):
    """--home 이 패키지 폴더와 다르면 코드 · 문서를 복사한다(이미 있는 conf 는 그대로, *.example 만 새로)."""
    acts = []
    for it in COPY_ITEMS:
        s = os.path.join(src, it)
        if not os.path.exists(s):
            continue
        d = os.path.join(home, it)
        acts.append(f'복사 {s} → {d}')
        if dry:
            continue
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        else:
            os.makedirs(home, exist_ok=True)
            shutil.copy2(s, d)
    for ex in glob.glob(os.path.join(src, 'conf', '*.example')):
        d = os.path.join(home, 'conf', os.path.basename(ex))
        acts.append(f'복사 {ex} → {d}')
        if not dry:
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copy2(ex, d)
    return acts


def write_conf(home, dsn, workspace, dry, python=None):
    """conf/memdb.conf: 없으면 만들고(0600), 있으면 준 키만 바꾼다. conf/memdb_roots: 없으면 워크스페이스 아래 전부."""
    acts = []
    conf = os.path.join(home, 'conf', 'memdb.conf')
    want = {}
    if dsn is not None:
        want['MEMDB_DSN'] = dsn
    if workspace is not None:
        want['MEMDB_WORKSPACE'] = workspace
    if python is not None:
        want['MEMDB_PYTHON'] = python
    if os.path.exists(conf):
        with open(conf, encoding='utf-8') as f:
            lines = f.read().splitlines()
        cur = cfg.read_file(conf)
        changed = {k: v for k, v in want.items() if cur.get(k) != v}
        if changed:
            out, done = [], set()
            for ln in lines:
                m = re.match(r'^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=', ln)
                if m and m.group(1) in changed:
                    out.append(f'{m.group(1)}={_q(changed[m.group(1)])}')
                    done.add(m.group(1))
                else:
                    out.append(ln)
            out += [f'{k}={_q(v)}' for k, v in changed.items() if k not in done]
            acts.append(f'설정 고침 {conf}: ' + ', '.join(sorted(changed)))
            if not dry:
                _write(conf, '\n'.join(out) + '\n', 0o600)
        else:
            acts.append(f'설정 그대로 {conf}')
    else:
        body = ['# memdb 설정 — 키 설명은 conf/memdb.conf.example · lib/memdb_config.py',
                f'MEMDB_DSN={_q(want.get("MEMDB_DSN") or cfg.KEYS["MEMDB_DSN"][0])}',
                f'MEMDB_WORKSPACE={_q(want.get("MEMDB_WORKSPACE") or cfg.KEYS["MEMDB_WORKSPACE"][0])}']
        if want.get('MEMDB_PYTHON'):
            body.append(f'MEMDB_PYTHON={_q(want["MEMDB_PYTHON"])}')
        acts.append(f'설정 만듦 {conf} (0600)')
        if not dry:
            _write(conf, '\n'.join(body) + '\n', 0o600)
    roots = os.path.join(home, 'conf', 'memdb_roots')
    if not os.path.exists(roots):
        ws = workspace or (cfg.read_file(conf).get('MEMDB_WORKSPACE') if os.path.exists(conf) else None) \
            or cfg.KEYS['MEMDB_WORKSPACE'][0]
        acts.append(f'범위 파일 만듦 {roots}: {ws}/**')
        if not dry:
            _write(roots, '# memdb 범위 — 한 줄에 폴더 하나(연 폴더 기준). 끝이 /** 면 그 아래 전부, # 은 주석.\n'
                          '# 여기 덮이는 세션만 기록 · 주입한다. 예시: conf/memdb_roots.example\n'
                          f'{ws}/**\n', 0o644)
    else:
        acts.append(f'범위 파일 그대로 {roots}')
    return acts


def _q(v):
    return '"' + v.replace('"', '\\"') + '"' if re.search(r'\s|#|"|\'', v) else v


def _write(fp, text, mode):
    # 설정이 링크(dotfiles 저장소 등)면 링크는 그대로 두고 가리키는 파일을 바꾼다 — os.replace 는 링크 자체를 덮는다
    if os.path.islink(fp):
        fp = os.path.realpath(fp)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    tmp = fp + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, fp)


# ---------------------------------------------------------------- DB

def ensure_db(dsn, exists, home, dry):
    acts = []
    name = _dbname(dsn)
    if not exists:
        acts.append(f'DB 만듦 {name}')
        if not dry:
            import psycopg2
            c = psycopg2.connect(_maint_dsn(dsn))
            c.autocommit = True
            try:
                with c.cursor() as cur:
                    cur.execute('create database "{}"'.format(name.replace('"', '""')))
            finally:
                c.close()
    schema = os.path.join(home if not dry else KIT, 'sql', 'schema.sql')
    acts.append(f'스키마 적용(멱등) {schema}')
    if not dry:
        p = subprocess.run(['psql', '-X', '-q', '-d', dsn, '-v', 'ON_ERROR_STOP=1', '-f', schema],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise InstallError('스키마 적용 실패: ' + (p.stderr.strip().splitlines() or ['?'])[-1])
    return acts


# ---------------------------------------------------------------- settings.json

def hook_command(python, home):
    return f'{shlex.quote(python)} {shlex.quote(os.path.join(home, "hooks", "memdb_hook.py"))}'


def _ours(cmd, home):
    return isinstance(cmd, str) and os.path.join(home, 'hooks', 'memdb_hook.py') in cmd


def load_settings(fp):
    if not os.path.exists(fp):
        return None, None
    with open(fp, 'rb') as f:
        raw = f.read()
    try:
        data = json.loads(raw.decode('utf-8-sig')) if raw.strip() else {}
    except ValueError as e:
        raise InstallError(f'{fp} 가 JSON 이 아님({e}) — 고치지 않음')
    if not isinstance(data, dict):
        raise InstallError(f'{fp} 맨 위가 객체가 아님 — 고치지 않음')
    return data, raw


def dump_settings(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def add_hooks(data, python, home):
    """반환 (바뀐 data, 더한 이벤트 목록). 이미 이 memdb 의 훅이 있는 이벤트는 그대로."""
    data = json.loads(json.dumps(data or {}))
    hooks = data.setdefault('hooks', {})
    if not isinstance(hooks, dict):
        raise InstallError('settings.json 의 "hooks" 가 객체가 아님 — 고치지 않음')
    added = []
    for ev in EVENTS:
        groups = hooks.get(ev)
        if groups is None:
            groups = hooks[ev] = []
        if not isinstance(groups, list):
            raise InstallError(f'settings.json hooks.{ev} 가 목록이 아님 — 고치지 않음')
        if any(_ours(h.get('command'), home) for g in groups if isinstance(g, dict)
               for h in (g.get('hooks') or []) if isinstance(h, dict)):
            continue
        h = {'type': 'command', 'command': hook_command(python, home), 'timeout': HOOK_TIMEOUT}
        if ev in ASYNC_EVENTS:
            h['async'] = True
        groups.append({'hooks': [h]})
        added.append(ev)
    return data, added


def remove_hooks(data, home):
    """이 memdb 의 훅만 뺀다(같은 묶음의 다른 훅은 남김). 빈 묶음 · 빈 이벤트 · 빈 hooks 는 지운다."""
    data = json.loads(json.dumps(data or {}))
    hooks = data.get('hooks')
    removed = []
    if not isinstance(hooks, dict):
        return data, removed
    for ev in list(hooks):
        groups = hooks[ev]
        if not isinstance(groups, list):
            continue
        new_groups = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get('hooks'), list):
                keep = [h for h in g['hooks'] if not (isinstance(h, dict) and _ours(h.get('command'), home))]
                if len(keep) != len(g['hooks']):
                    removed.append(ev)
                    if not keep:
                        continue
                    g = dict(g, hooks=keep)
            new_groups.append(g)
        if ev in removed and not new_groups:
            del hooks[ev]
        else:
            hooks[ev] = new_groups
    if not hooks and removed:
        del data['hooks']
    return data, [e for e in EVENTS if e in removed] + sorted(set(removed) - set(EVENTS))


def backup_file(fp, dry):
    if not os.path.exists(fp):
        return None
    b = fp + BAK_TAG + now_tag()
    if not dry:
        shutil.copy2(fp, b)
    return b


def write_settings(fp, data, raw_before, dry):
    acts = []
    b = backup_file(fp, dry)
    if b:
        acts.append(f'백업 {b}')
    acts.append(f'씀 {fp}')
    if not dry:
        _write(fp, dump_settings(data).decode('utf-8'), 0o600 if raw_before is None else os.stat(fp).st_mode & 0o777)
    return acts


# ---------------------------------------------------------------- CLAUDE.md

def rules_text(home):
    with open(os.path.join(home if os.path.isdir(os.path.join(home, 'claude-md')) else KIT, 'claude-md',
                           'memdb-rules.md'), encoding='utf-8') as f:
        return f.read()


def append_claude_md(fp, text, dry):
    """규칙 조각을 CLAUDE.md 끝에 한 번 덧붙인다. 이미 조각(begin … end)이 있으면: 같으면 그대로, 다르면(판 올리기 —
    0.6 조각이 남아 0.7 · 0.8 규칙을 모르게 되던 것, 12-17 검토 결함) 백업 뒤 그 자리를 새 조각으로 바꾼다.
    끝 표시가 없으면(손으로 고친 것) 건드리지 않고 안내만."""
    if os.path.exists(fp):
        with open(fp, encoding='utf-8') as f:
            cur = f.read()
        i = cur.find(CLAUDE_MD_BEGIN)
        if i >= 0:
            j = cur.find(CLAUDE_MD_END, i)
            if j < 0:
                return [f'CLAUDE.md 그대로 — 조각 시작 표시는 있는데 끝 표시({CLAUDE_MD_END})가 없음. '
                        f'옛 조각을 손으로 지우고 다시 --write-claude-md {fp}']
            j += len(CLAUDE_MD_END)
            new = text.strip('\n')
            if cur[i:j] == new:
                return [f'CLAUDE.md 그대로(같은 조각 있음) {fp}']
            acts = []
            b = backup_file(fp, dry)
            if b:
                acts.append(f'백업 {b}')
            acts.append(f'CLAUDE.md 규칙 조각을 이 판으로 바꿈(조각 밖은 그대로 · 조각 안에 손으로 넣은 줄은 백업에) {fp}')
            if not dry:
                _write(fp, cur[:i] + new + cur[j:], os.stat(fp).st_mode & 0o777)
            return acts
    else:
        cur = ''
    acts = []
    b = backup_file(fp, dry)
    if b:
        acts.append(f'백업 {b}')
    acts.append(f'CLAUDE.md 끝에 규칙 조각 덧붙임 {fp}')
    if not dry:
        sep = '' if not cur or cur.endswith('\n\n') else ('\n' if cur.endswith('\n') else '\n\n')
        _write(fp, cur + sep + text.rstrip('\n') + '\n', 0o644 if not cur else os.stat(fp).st_mode & 0o777)
    return acts


# ---------------------------------------------------------------- 명령

def default_settings():
    return os.path.join(os.path.expanduser('~'), '.claude', 'settings.json')


def cmd_install(a):
    home = os.path.realpath(os.path.expanduser(a.home or os.environ.get('MEMDB_HOME') or KIT))
    os.environ['MEMDB_HOME'] = home
    os.environ.pop('MEMDB_CONF', None)
    cfg.reload()
    conf_vals = cfg.read_file(os.path.join(home, 'conf', 'memdb.conf'))
    dsn = a.dsn or os.environ.get('MEMDB_DSN') or conf_vals.get('MEMDB_DSN') or cfg.KEYS['MEMDB_DSN'][0]
    dsn = cfg.expand(dsn)
    workspace = os.path.expanduser(a.workspace) if a.workspace else None
    settings = a.settings or default_settings()
    python = a.python or sys.executable
    tag = '(시험 — 아무것도 바꾸지 않음) ' if a.dry_run else ''
    say(f'{tag}memdb 설치 — 패키지 {KIT} → MEMDB_HOME {home}')
    say(f'  DSN {redact(dsn)} · settings {settings} · python {python}')

    say('[1] 사전 점검')
    checks = check_python()
    if not shutil.which('psql'):
        checks.append(('psql', False, 'PATH 에 없음 — PostgreSQL 클라이언트 설치 필요'))
    else:
        checks.append(('psql', True, shutil.which('psql')))
    try:
        load_settings(settings)
        checks.append(('settings.json', True, settings if os.path.exists(settings) else f'{settings} (없음 → 만든다)'))
    except InstallError as e:
        checks.append(('settings.json', False, str(e)))
    exists = True
    if not a.no_db and all(ok for _n, ok, _d in checks):
        srv, exists = check_server(dsn)
        checks += srv
    for name, ok, detail in checks:
        say(f'  {"됨" if ok else "안 됨"}  {name}: {detail}')
    bad = [n for n, ok, _d in checks if not ok]
    if bad:
        raise InstallError('사전 점검 실패: ' + ', '.join(bad) + ' — 아무것도 바꾸지 않음')

    say('[2] 파일')
    if home != KIT:
        for x in copy_tree(KIT, home, a.dry_run):
            say('  ' + x)
    else:
        say(f'  제자리 설치(복사 없음) {home}')
    for x in write_conf(home, a.dsn and dsn, workspace, a.dry_run, python=python):
        say('  ' + x)

    say('[3] DB · 스키마')
    if a.no_db:
        say('  건너뜀(--no-db)')
    else:
        for x in ensure_db(dsn, exists, home, a.dry_run):
            say('  ' + x)

    say('[4] Claude Code 훅(settings.json)')
    data, raw = load_settings(settings)
    new, added = add_hooks(data or {}, python, home)
    if added:
        say(f'  더함: {" · ".join(added)}' + (f' (그대로: {" · ".join(e for e in EVENTS if e not in added)})'
                                             if len(added) < len(EVENTS) else ''))
        for x in write_settings(settings, new, raw, a.dry_run):
            say('  ' + x)
    else:
        say('  이미 6개 모두 있음 — 그대로')

    say('[5] CLAUDE.md 규칙 조각')
    text = rules_text(home if not a.dry_run else KIT)
    if a.write_claude_md:
        fp = a.claude_md or os.path.join(os.path.dirname(settings), 'CLAUDE.md')
        for x in append_claude_md(fp, text, a.dry_run):
            say('  ' + x)
    else:
        say(f'  아래 글을 ~/.claude/CLAUDE.md 끝에 붙이면 모델이 memdb 를 쓴다(--write-claude-md 로 자동). '
            f'파일: {os.path.join(home, "claude-md", "memdb-rules.md")}')
        say('-' * 60)
        say(text.rstrip('\n'))
        say('-' * 60)

    say('[6] memdb health')
    if a.dry_run or a.no_db:
        say('  건너뜀' + ('(--dry-run)' if a.dry_run else '(--no-db)'))
        return 0
    env = dict(os.environ, MEMDB_HOME=home)
    if a.dsn:
        env['MEMDB_DSN'] = dsn
    p = subprocess.run([python, os.path.join(home, 'bin', 'memdb'), 'health'], capture_output=True, text=True, env=env)
    for ln in (p.stdout + p.stderr).strip().splitlines():
        say('  ' + ln)
    if p.returncode != 0:
        raise InstallError('memdb health 실패')
    say('끝. 새 Claude Code 세션부터 훅이 돈다. 되돌리기: uninstall.sh')
    return 0


def cmd_uninstall(a):
    home = os.path.realpath(os.path.expanduser(a.home or os.environ.get('MEMDB_HOME') or KIT))
    settings = a.settings or default_settings()
    tag = '(시험 — 아무것도 바꾸지 않음) ' if a.dry_run else ''
    say(f'{tag}memdb 되돌리기 — MEMDB_HOME {home}')
    data, raw = load_settings(settings)
    if data is None:
        say(f'  {settings} 없음 — 훅 등록 없음')
    else:
        new, removed = remove_hooks(data, home)
        if not removed:
            say(f'  {settings}: 이 memdb 의 훅 없음 — 그대로')
        else:
            say(f'  뺌: {" · ".join(removed)}')
            out = dump_settings(new)
            # 설치 전 백업과 내용이 같으면 그 파일 그대로(줄바꿈 · 들여쓰기까지) 되돌린다
            for b in sorted(glob.glob(settings + BAK_TAG + '*'), reverse=True):
                try:
                    with open(b, 'rb') as f:
                        braw = f.read()
                    if json.loads(braw.decode('utf-8-sig')) == new:
                        out = braw
                        say(f'  설치 전 백업과 내용이 같아 그 파일로: {b}')
                        break
                except (OSError, ValueError):
                    continue
            bk = backup_file(settings, a.dry_run)
            say(f'  백업 {bk}')
            if not a.dry_run:
                _write(settings, out.decode('utf-8'), os.stat(settings).st_mode & 0o777)
            say(f'  씀 {settings}')
    if a.drop_db:
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            raise InstallError('--drop-db 에는 psycopg2 가 필요함 (MEMDB_PYTHON 으로 psycopg2 가 있는 python 을 준다)')
        os.environ['MEMDB_HOME'] = home
        cfg.reload()
        dsn = a.dsn or cfg.get('MEMDB_DSN')
        name = _dbname(dsn)
        if not a.yes:
            if not sys.stdin.isatty():
                raise InstallError(f'DB {name} 를 지우려면 --yes 를 함께 준다')
            if input(f'DB {name} 를 지운다(되돌릴 수 없음). 이름을 다시 쓰면 진행: ').strip() != name:
                raise InstallError('취소')
        say(f'  DB 지움 {name}')
        if not a.dry_run:
            import psycopg2
            c = psycopg2.connect(_maint_dsn(dsn))
            c.autocommit = True
            try:
                with c.cursor() as cur:
                    cur.execute('drop database if exists "{}"'.format(name.replace('"', '""')))
            except psycopg2.Error as e:
                raise InstallError(f'DB {name} 를 지우지 못함 — {str(e).strip().splitlines()[0]} '
                                   '(배달원 memdb dispatch 등 연결을 먼저 끊는다)')
            finally:
                c.close()
    else:
        say('  DB 는 그대로(지우려면 --drop-db --yes)')
    say(f'  파일은 지우지 않았다: {home} · CLAUDE.md 에 붙인 규칙 조각({CLAUDE_MD_BEGIN} … {CLAUDE_MD_END})은 손으로 뺀다')
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog='memdb_install', description='memdb 설치 · 되돌리기')
    sp = p.add_subparsers(dest='cmd', required=True)
    x = sp.add_parser('install')
    x.add_argument('--dry-run', action='store_true', help='무엇을 할지만 보이고 바꾸지 않는다(점검은 한다)')
    x.add_argument('--home', help='MEMDB_HOME(기본: 이 패키지 폴더 — 제자리 설치). 다르면 코드를 그리로 복사')
    x.add_argument('--dsn', help='libpq 접속 문자열(예: "host=devbox port=5432 dbname=claude_mem user=me")')
    x.add_argument('--workspace', help='워크스페이스 최상위 폴더(기본 ~/Workspace)')
    x.add_argument('--settings', help='Claude Code settings.json (기본 ~/.claude/settings.json)')
    x.add_argument('--write-claude-md', action='store_true', help='규칙 조각을 CLAUDE.md 끝에 덧붙인다')
    x.add_argument('--claude-md', help='덧붙일 CLAUDE.md (기본: settings.json 과 같은 폴더의 CLAUDE.md)')
    x.add_argument('--python', help='훅을 돌릴 python(기본: 지금 python)')
    x.add_argument('--no-db', action='store_true', help='DB 점검 · 생성 · 스키마 · health 를 건너뛴다')
    x.set_defaults(fn=cmd_install)
    x = sp.add_parser('uninstall')
    x.add_argument('--dry-run', action='store_true')
    x.add_argument('--home', help='되돌릴 memdb 의 MEMDB_HOME(기본: 이 패키지 폴더)')
    x.add_argument('--settings', help='Claude Code settings.json (기본 ~/.claude/settings.json)')
    x.add_argument('--drop-db', action='store_true', help='DB 도 지운다(되돌릴 수 없음)')
    x.add_argument('--dsn', help='--drop-db 의 대상(기본: 설정의 MEMDB_DSN)')
    x.add_argument('--yes', action='store_true', help='--drop-db 확인을 묻지 않는다')
    x.set_defaults(fn=cmd_uninstall)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except InstallError as e:
        print(f'memdb 설치: {e}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
