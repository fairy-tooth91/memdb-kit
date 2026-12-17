# memdb-kit

한국어 | [English](README.en.md)

Claude Code 세션의 기억을 PostgreSQL 에 두는 훅 + 명령 묶음. 판 0.8.2 ([변경 기록](docs/CHANGELOG.md))

> **English summary** — memdb-kit stores Claude Code session memory (current state, decisions, todos, done items, facts, raw prompts) in PostgreSQL instead of markdown notes. Six Claude Code hooks record transcripts and compaction summaries and inject a compact "current state" (≤4000 chars) at session start, after compaction, and when a prompt asks about past work. A small CLI (`memdb`) lets the model search (`ask`, `find`, `show`) and record (`wrap`, `add`) with one tool call. Secrets and `<private>…</private>` spans are masked before anything is stored. Sessions can hand work to each other through the DB (`memdb task put` — the body is written once, the receiver is woken with a one-line signal or by an optional dispatcher daemon, results come back as one line), including sessions on another machine via Remote Control. Requires PostgreSQL ≥ 14 with `ltree` and `pg_trgm`, python ≥ 3.8 and psycopg2. Install with `./install.sh --dsn "…"`, remove with `./uninstall.sh`. Korean-first docs; Korean stemming is rule-based (no morphological analyzer). License: MIT (see `LICENSE`).

## 무엇인가

마크다운 저장 파일로 세션을 이어 가면, 이어받을 때마다 모델이 파일을 여러 번 읽고 grep 해야 하고(도구 호출마다 문맥 전체를 다시 읽는다), 저장을 잊거나 헛돌기 쉽다. memdb 는

- **저장을 훅이 한다** — 응답 끝 · 요약 직전 · 세션 끝에 사람 입력 · 바뀐 파일 · 명령을 원문으로 뽑고, 요약(compact) 때 요약 끝의 네 블록(현재 상태 · 결정 · 할 일 · 끝난 일)을 항목으로 넣는다
- **필요한 것을 훅이 넣어 준다** — 세션 시작 · 요약 뒤 첫 입력에 「지금 상태」 묶음, 지난 일을 묻는 입력에 관련 항목 4건
- **찾기는 한 번에** — `memdb ask "질문"` 이 목록과 1위 본문을 한 번에 돌려준다. 한국어 조사 · 어미를 떼고, 같은 말(도커 = docker)을 묶고, 0건이면 OR · 지난 기록까지 스스로 넓힌다
- **비밀값은 넣기 전에 가린다** — API 키 · 토큰 · 비밀번호 꼴 · PEM 과 `<private>…</private>` 구간은 DB · 로그에 들어가기 전에 `[가림:종류]` · `[private 생략]` 으로 바뀐다(0.7.0)
- **wrap 을 잊어도 남는다** — wrap 없이 끝난 세션의 사람 입력에서 규칙으로 뜻 후보(미확인)를 뽑아 두고, 상태에 한 줄로 알린다(`memdb pending` · `confirm` · `dismiss`)
- **세션끼리 일을 시킬 때 토큰이 적게** — `memdb task put` 은 본문을 DB 에 한 번만 쓰고, 받는 세션은 신호 한 줄(또는 배달원 `memdb dispatch`)로 깨어나 훅이 본문을 붙인다. 답장 대신 `task done` 한 번, 보낸 쪽은 다음 입력에 끝남 한 줄을 받는다. 다른 기기는 압축 글 + 한 줄 보고(Remote Control)로(0.8.x)

## 동작 그림

```
Claude Code                         memdb 훅(hooks/memdb_hook.py)                     PostgreSQL (스키마 mem)
───────────                         ─────────────────────────────                     ──────────────────────
세션 시작 ─ SessionStart ─────────▶ 범위 안이면 state 묶음 주입(≤4000자) ◀──────────── items · tasks
사람 입력 ─ UserPromptSubmit ─────▶ 요약 뒤 첫 입력이면 state, 「지난번 · 왜 · #일감」 ─▶ mem.search(…)
                                    이면 관련 항목 4건(≤600자), 알림(inbox) — 한 번에
응답 끝  ─ Stop(비동기) ──────────▶ transcript 새 줄 → 사람 입력 · 바뀐 파일 · 명령 ───▶ items(kind raw)
요약 직전 ─ PreCompact ────────────▶ 같은 추출 + 「요약 끝에 네 블록을 써라」 지시 출력
요약 직후 ─ PostCompact ───────────▶ 네 블록 → context · decision · todo · done ────────▶ items
세션 끝  ─ SessionEnd ─────────────▶ 같은 추출(+ wrap 없이 끝났으면 뜻 후보) ─────────▶ items(unconfirmed)
모델    ─ Bash: memdb ask/find/show/wrap/add/task … ──────────────────────────────────▶ (같은 DB)
배달원(선택) ─ memdb dispatch(상주) ◀── LISTEN memdb_tasks ── tasks 넣기 · 끝남
             └ 쉬는 방에 한 줄 [memdb 일 N건 — task#…] 을 넣어 깨움(MEMDB_WAKE_CMD)
```

- 범위 파일(`conf/memdb_roots`)에 덮이는 폴더에서 연 세션만 기록 · 주입한다
- 훅은 어떤 오류에도 Claude Code 를 막지 않는다(늘 exit 0, 2초 안, 오류는 `log/hook-errors.log` 한 줄)
- path: 워크스페이스 최상위(`~/Workspace`) → `ws`, 그 아래 폴더 → `ws.proj.svc` 처럼 ltree. 찾기는 조상 + 자손, 상태는 그 path 만

## 설치

필요한 것: PostgreSQL 14 이상(+ contrib: `ltree` · `pg_trgm`), `psql`, python 3.8 이상 + psycopg2(`pip install psycopg2-binary`), 접속할 역할에 DB 를 만들 권한(또는 미리 만든 빈 DB).

```bash
git clone <이 저장소> ~/memdb-kit && cd ~/memdb-kit
./install.sh --dry-run --dsn "host=/var/run/postgresql dbname=claude_mem"   # 무엇을 할지만 본다
./install.sh --dsn "host=/var/run/postgresql dbname=claude_mem"            # 설치
```

`install.sh` 가 하는 일(멱등 — 여러 번 돌려도 된다):

1. 사전 점검: python ≥ 3.8 · psycopg2 · psql · settings.json(JSON 인지) · PostgreSQL ≥ 14 · 확장 ltree · pg_trgm · (DB 가 없으면) 만들 권한. 하나라도 안 되면 아무것도 바꾸지 않고 끝낸다
2. 파일: `--home DIR` 를 주면 코드를 그리로 복사(기본은 이 폴더에서 바로 씀). `conf/memdb.conf`(0600) · `conf/memdb_roots`(처음엔 `<워크스페이스>/**`)를 없을 때 만든다
3. DB · 스키마: DB 가 없으면 만들고 `sql/schema.sql` 을 적용
4. `~/.claude/settings.json` 에 훅 6개(SessionStart · UserPromptSubmit · Stop(비동기) · PreCompact · PostCompact · SessionEnd)를 더한다 — 먼저 `settings.json.memdb-bak-<시각>` 으로 백업, 이미 있으면 그대로, 다른 훅 · 다른 키는 건드리지 않는다
5. CLAUDE.md 규칙 조각(`claude-md/memdb-rules.md`)을 **출력만** 한다. `--write-claude-md` 를 주면 `~/.claude/CLAUDE.md` 끝에 한 번 덧붙인다 — 이미 붙은 조각이 이 판과 다르면(판 올리기) 백업 뒤 그 조각(`begin` … `end`)만 새것으로 바꾼다
6. `memdb health`

옵션: `--dry-run` · `--home DIR` · `--dsn DSN` · `--workspace DIR` · `--settings FILE` · `--write-claude-md` · `--claude-md FILE` · `--python PY` · `--no-db`

다른 PC 의 DB 에 붙는 경우(예: 노트북에서 VPN · 사설망으로 개발 서버의 PostgreSQL 에): 서버에서 그 주소의 접속을 허용(`listen_addresses` · `pg_hba.conf`)한 뒤 `--dsn "host=devbox port=5432 dbname=claude_mem user=me"`. 비밀번호는 DSN 에 쓰지 말고 `~/.pgpass` 에 둔다. memdb 는 서버 설정을 바꾸지 않는다.

## 설정

`conf/memdb.conf`(예시 [`conf/memdb.conf.example`](conf/memdb.conf.example)) 또는 같은 이름의 환경 변수. 환경 변수가 이긴다.

| 키 | 기본 | 뜻 |
|---|---|---|
| `MEMDB_DSN` | `dbname=claude_mem` | libpq 접속 문자열(소켓 · TCP) |
| `MEMDB_WORKSPACE` · `MEMDB_WS_LABEL` | `~/Workspace` · `ws` | 워크스페이스 최상위와 그 path 라벨 |
| `MEMDB_ROOTS_FILE` | `conf/memdb_roots` | 범위 파일 — 한 줄에 폴더, 끝 `/**` 면 그 아래 전부([예시](conf/memdb_roots.example)) |
| `MEMDB_INJECT` | `1` | `0` 이면 기록만 하고 주입하지 않는다 |
| `MEMDB_TOPICS_FILE` | `conf/topics.json` | `memdb topic seed` 의 토픽 사전 씨앗([예시](conf/topics.json.example)) |
| `MEMDB_PG_START` | (없음) | 로컬 PostgreSQL 을 직접 띄우는 경우의 기동 스크립트([예시](conf/pg-start.sh.example)) |
| `MEMDB_BACKUP_DIR` · `MEMDB_BACKUP_KEEP` · `MEMDB_LOG_DIR` | `backup/` · 14 · `log/` | 백업 · 훅 오류 로그 |
| `MEMDB_PYTHON` | (install 이 적음) | `bin/memdb` 를 돌릴 python |
| `MEMDB_NOISE_PREFIXES` | (없음) | 다른 훅이 넣는 입력의 머리(원문 추출 · 선주입에서 뺀다) |
| `MEMDB_META_HUMAN` | (없음) | `telegram` 이면 isMeta 로 오는 텔레그램 채널 입력(`<channel source="plugin:telegram…">`)을 사람 입력으로 기록(태그는 벗김). 다른 isMeta 입력은 그대로 뺀다 |
| `MEMDB_TRANSPORT_FILE` | `conf/transport` | `task put` 의 받는 path 접두 → `db`(같은 DB) · `rc`(다른 기기, 압축 글) [+ SendMessage 주소]([예시](conf/transport.example)) |
| `MEMDB_WAKE_CMD` | (없음) | 배달원이 쉬는 방에 한 줄을 넣는 명령 틀 — `{path}` `{target}` `{text}` 를 셸 인용해 채운다. 비우면 깨우지 않고 쌓기만 |
| `MEMDB_WAKE_TARGETS` | `conf/wake_targets` | 배달원이 깨울 곳 — 한 줄에 `path 깨울곳`(깨울곳 = 명령 틀의 `{target}`)([예시](conf/wake_targets.example)) |
| `MEMDB_CC_SOCKS` | `/tmp/cc-socks` | Claude Code 내장 SendMessage 소켓 폴더(`memdb who` 가 보이는 주소 `uds:<여기>/<pid>.sock`) |
| `MEMDB_HOME` · `MEMDB_CONF` | 이 폴더 · `conf/memdb.conf` | memdb 가 사는 곳 · 설정 파일 위치 |

## 명령

`bin/memdb <명령>` (PATH 에 넣거나 `alias memdb=~/memdb-kit/bin/memdb`). 출력은 짧게, 목록은 한 줄씩(≤160자).

| 명령 | 하는 일 |
|---|---|
| `state [--path P]` | 지금 상태 묶음(훅이 주입하는 글) |
| `ask "질문"` | 관련 상위 5 목록 + 1위 본문(≤2000자) — 지난 일은 먼저 이것 |
| `find 낱말… [--kind K] [--topic T] [--since D] [--history] [--raw] [-n N]` · `show ID` | 찾기 · 본문 |
| `wrap [--path P] [--topic T] < 글` | 네 블록 글(현재 상태 · 결정 · 할 일 · 끝난 일)로 마무리 — 요약 훅과 같은 규칙. 새 결정 · 할 일과 제목이 비슷한 옛 항목은 「대체 후보」로 보인다(자동 대체 없음) |
| `add --kind K --title T [--body B] [--issue I] [--topic T]` · `add --batch -` | 항목 넣기(대체 후보도 보임) |
| `done ID` · `supersede OLD NEW` · `invalid ID` | 상태 바꾸기(결정 대체는 경과 줄을 남김) |
| `pending [--path P]` · `confirm ID [--kind K]` · `dismiss ID…` | 미확인 뜻 후보(wrap 없이 끝난 세션에서 규칙으로 뽑음) 보기 · 정식 항목으로 · 버리기 |
| `hygiene [--path P] [--inbox]` | 위생 보고 — 비슷한 결정 · 할 일 쌍, 오래된 할 일 · 미확인(SessionStart 가 주 1회 백그라운드로 inbox 에) |
| `redact-scan [--path P] [--apply]` | 이미 들어간 글의 비밀값 훑기(값은 보이지 않음). `--apply` 는 백업 뒤 제자리 가림 |
| `topics` · `topic add/alias/seed` · `synonym add/list` | 토픽(트랙) 사전 · 같은 말 표 |
| `note put/get` · `inbox put/take` | 긴 글 · 참고 알림(깨우지 않음 — 받는 쪽 다음 입력에 붙음) |
| `task put --to a[,b…] --title T [--priority urgent\|normal\|low] [--transport auto\|db\|rc] < 본문` · `task put --batch -` | 세션 간 일 넣기 — 본문은 note 하나, 받는 곳마다 한 줄(깨울 때만 SendMessage 신호 「task#N」, 다른 기기면 압축 글). `--from-message` 는 받은 압축 글 · 한 줄 보고를 이 DB 에 |
| `task take/done/fail/ask/show/list` · `task send/set`(예전 꼴) | 일 가져가기 · 끝내기(결과 한 줄) · 실패 · 질문 · 보기 · 목록 |
| `who [path]` | 그 path 의 세션 · 쉼/일함 · 마지막 활동 · SendMessage 주소 |
| `dispatch [--once] [--scope P] [--wake-cmd 틀] [--targets 파일] [--dry-run]` | 배달원(상주) — 쉬는 방을 깨우고 허브에 끝남을 묶어 알림([설치](docs/INSTALL-devbox.md)) |
| `roots` | 범위 파일 내용과 줄마다 덮는 path · 세션 수 |
| `import DIR…` · `export [--path P]` | 예전 마크다운 저장본(`claude-sessions/`) 가져오기 · DB → 마크다운 |
| `retitle` · `dedupe-todos` · `backfill-topics` | 정리(모두 `--dry-run` 가능, 멱등) |
| `backup` · `health` | `pg_dump` 백업(14개 유지) · 상태 점검(배달원 박동 · 안 배달된 일 포함) |

설계와 규칙의 자세한 것은 [docs/DESIGN.md](docs/DESIGN.md), 표는 [docs/SCHEMA.md](docs/SCHEMA.md).

## CLAUDE.md 규칙

훅만으로도 저장 · 주입은 되지만, 모델이 「지난 일은 먼저 DB 에서 찾고, 바뀔 때마다 wrap 한다」를 알아야 효과가 난다. [`claude-md/memdb-rules.md`](claude-md/memdb-rules.md) 를 `~/.claude/CLAUDE.md` 끝에 붙인다(`install.sh --write-claude-md`). **판을 올릴 때도** `install.sh --write-claude-md` 를 다시 돌린다 — 옛 조각이 남으면 모델이 새 판의 규칙(`<private>` · pending · task put 등)을 모른다. 조각이 다르면 백업 뒤 그 자리만 바꾸고, 같으면 그대로 둔다(손으로 붙였다면 옛 조각을 지우고 새것을 붙인다). 요지:

- 이어받기는 훅이 넣는 `[memdb 상태 — …]` 에서. 저장 파일을 따로 읽지 않는다
- 지난 일: `[memdb 관련]` → `memdb ask` 한 번 → `find` · `show`. 답에 근거 `#id`
- 기록: 결정 · 할 일 · 끝난 일이 생긴 턴 끝에 `memdb wrap` 한 번, 안전 사실은 `add --kind fact`. 남기면 안 되는 글은 `<private>…</private>`
- 세션 간: 참고는 `inbox put`, 일은 `task put` + 신호 한 줄, 확인 답장 없음 · 결과는 `task done` 한 번

## 시험

```bash
export MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres"   # CREATEDB 권한이 있는 역할
python3 tests/test_memdb.py      # 기능 시험(임시 DB claude_mem_kittest_* · 임시 워크스페이스, 끝나면 지움)
python3 tests/test_tasks.py      # 세션 간 일(0.8.0 — task put/take/done · who · 훅 한 줄)
python3 tests/test_rc_dispatch.py  # 다른 기기 rc · transport · 배달원(0.8.1 — 깨우기는 파일에 적는 가짜 명령)
python3 tests/test_install.py    # install → 훅 6개 모의 실행 → uninstall (임시 HOME · 임시 DB)
python3 tests/test_tcp.py        # TCP DSN 으로 CLI · 훅(MEMDB_TEST_TCP_ADMIN_DSN 이 없으면 127.0.0.1 중계)
python3 tests/test_scrub.py      # 공개 전 점검(DB 필요 없음)
```

실제 `~/.claude` · 실제 DB 는 건드리지 않는다. `test_memdb.py` 의 큰 transcript 시험은 400MB 파일을 만든다(`MEMDB_SKIP_MB=20` 으로 줄일 수 있다).

## 한계

- **PostgreSQL 이 필요하다**(14 이상, contrib 확장 ltree · pg_trgm). SQLite 판은 없다
- **한국어 형태소 분석이 없다** — 조사 · 어미 떼기는 규칙(목록)이다. 드물게 명사 끝을 조사로 잘못 뗄 수 있고(같은 말 표에 넣으면 막힌다), 영어는 낱말 그대로 본다
- 한국어 낱말 정규식은 trigram 색인을 쓰지 못해 검색은 path 범위를 순차로 훑는다. 항목 1만 건대에서 한 번 50–250ms
- 요약 블록은 모델이 요약 끝에 네 블록을 써야 들어간다. 제목을 못 알아보면 그 요약은 summary 로만 남고 오류 로그에 한 줄 남는다
- 범위 판정 · path 는 연 폴더 기준이다. 세션 중에 `cd` 해도 path 는 바뀌지 않는다
- 훅 시간 상한(2초) 안에서 큰 transcript 는 여러 번에 나눠 추출한다
- 워크스페이스 밖에서 연 세션은 `ext.…` path 가 된다
- 비밀값 가림은 꼴(정규식) 기반이다 — 알려진 머리(`sk-` · `ghp_` · `AKIA` …)와 `password=` · `Authorization:` 같은 열쇠 뒤 값을 넓게 가린다(놓치는 것보다 지나치게 가리는 쪽). 꼴이 없는 비밀값은 `<private>` 로 감싼다. 이미 들어간 글은 `memdb redact-scan` 으로 본다
- 배달원(`memdb dispatch`)은 상주 프로세스와, 방에 입력을 넣는 방법(`MEMDB_WAKE_CMD` — tmux 등)이 있어야 한다. 없으면 받는 쪽은 다음 입력 · 세션을 열 때 일을 받는다

## 되돌리기

배달원을 상주시켰으면 먼저 끈다(systemd `systemctl --user stop memdb-dispatch` · tmux 창 닫기) — 켜 둔 채 `--drop-db` 하면 연결이 남아 DB 를 지우지 못한다.

```bash
./uninstall.sh                       # settings.json 에서 이 memdb 의 훅만 뺀다(백업 뒤). 설치 전과 내용이 같으면 그 백업 그대로
./uninstall.sh --drop-db --yes       # DB 까지 지운다(되돌릴 수 없음 — 먼저 memdb backup 또는 memdb export)
```

파일(`MEMDB_HOME`)과 CLAUDE.md 에 붙인 규칙 조각(`<!-- memdb-kit:begin -->` … `<!-- memdb-kit:end -->`)은 지우지 않는다 — 손으로 뺀다. DB 내용을 마크다운으로 남기려면 `memdb export --path <path> > 저장.md`.

## 라이선스

MIT — [LICENSE](LICENSE). 기여 방법은 [CONTRIBUTING.md](CONTRIBUTING.md).
