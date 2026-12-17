# memdb 변경 기록

판 규칙: `주.부.수`. 스키마(표 · 칸 · 함수)가 바뀌면 **부**, 명령 · 훅 동작만 바뀌면 **수**. 바꿀 때마다 이 파일 맨 위에 절을 더하고, [SCHEMA.md](SCHEMA.md) 와 `sql/schema.sql` 끝의 `schema_version` 을 올린다. 각 절은 「스키마 · 명령 · 훅 · 설정 · 되돌리기」 순서.

0.5.x 까지는 한 사람의 개인 환경에서 쓰던 판이다. 0.6.0 은 그것을 다른 PC 에 설치할 수 있게 묶은 첫 패키지 판이다.

---

## 0.8.2 — 채널 입력(텔레그램)을 사람 입력으로 기록하는 설정

훅이 `isMeta` 표시가 붙은 입력을 통째로 버려, 텔레그램 채널 플러그인으로 들어온 사람 입력이 원문(raw)에 남지 않던 것을 설정 하나로 고친다. 기본은 그대로(꺼짐).

- 스키마: 없음(`schema_version = '0.8.2'` 만)
- 명령: 없음
- 훅: 원문 추출(`_human_text`)이 설정이 켜졌을 때 `isMeta` 이면서 본문이 `<channel source="plugin:telegram…">` 로 시작하는 줄을 사람 입력으로 본다. 감싼 `<channel …>…</channel>` 태그는 벗기고 본문만 `사람 입력:` 으로 기록(보낸 사람 · 번호 속성은 남기지 않음). 모델이 일하는 도중 들어온 입력(`type: attachment`, `attachment.type: queued_command`, `attachment.prompt` 가 같은 `<channel …>` 꼴)도 같게 기록하고, 같은 `message_id` 가 턴 시작 입력과 도중 입력으로 둘 다 오면 한 번만(이번 읽기 안에서) 넣는다. 다른 채널 · 다른 세션 메시지 · 정기 작업 입력(`isMeta`)은 켜도 뺀다
- 설정(새 키): `MEMDB_META_HUMAN`(기본 비움 = 0.8.1 과 같음, 쉼표로 나눔, 값은 `telegram`)
- 시험: `tests/test_memdb.py` C47(꺼짐 · 켜짐 · 도중 입력 · 겹침 · 모르는 값)
- 되돌리기: 설정을 비우거나 코드를 0.8.1 판으로. DB 는 바뀐 것이 없다

## 0.8.1 — 세션 간 일 2단계: 다른 기기(Remote Control) · transport · 허브 배달원

설계 [DESIGN.md](DESIGN.md) 13절 2 · 3. 다른 기기는 DB 를 네트워크로 열지 않고 압축 본문 + 한 줄 보고로, 허브는 일마다가 아니라 묶음마다 한 턴으로.

- 마무리(같은 날): 배달원 알림(LISTEN) 연결이 DB 재시작 등으로 끊겨도 죽지 않고 다시 붙음 · `uninstall --drop-db` 가 연결이 남아 실패하면 안내 한 줄 · 예시 설정에 0.8 키 · `.gitignore` 에 conf/transport · conf/wake_targets

- 스키마(멱등): `tasks` 칸 `priority`(urgent · normal · low, 기본 normal — 옛 `urgent` 참은 urgent 로) · `transport`(db · rc · rc_in, 기본 db) · `batch_id` · `woken_at` · `wake_n` · `waited_at` · `wait_reported_at` · `ext_ref` · `reply_to`, 검사 조건 2개, 유일 부분 색인 `tasks_ext_ref`, 함수 `mem.tasks_notify()` + 트리거 `tasks_notify`(insert · status · question 변경 → `pg_notify('memdb_tasks', json)`). `create or replace trigger` 라 PostgreSQL 14 이상. `schema_version = '0.8.1'`
- 명령: `task put --transport auto|db|rc`(auto = `conf/transport` 가장 긴 접두 → 이 DB 의 세션 기록 → 범위 안이면 db, 아니면 거절하고 `--transport rc` 안내) · `--priority urgent|normal|low` · `--rc-max`(기본 1500) · `--from-message [-|파일]`(받은 rc 글 · 한 줄 보고 → 이 DB, 글이 없으면 이 세션 transcript 에서). rc 대상 출력은 「아래 글 그대로 SendMessage to=…」 + 압축 글 `[task#12 보낸path · 제목 · note#34]` + 본문(≤1,500자, 넘으면 요점 + 원본 note 번호), 같은 본문 여러 rc 곳은 글 한 번. `low` 는 「깨우지 않음」, 배달원이 깨울 방들은 「배달원이 깨움 · 신호 보내지 않음」 한 줄. rc_in 일의 `task done · fail · ask` 는 끝 줄에 한 줄 보고 `[task#12 끝|실패|질문 — …]`(≤200자). `task list` · 상태 「보낸 일」에 `[rc]` · `[rc_in]` · `[low]`. 새 명령 `memdb dispatch [--once] [--scope] [--wake-cmd] [--targets] [--batch-s 120] [--done-every-s 600] [--tick 5] [--dry-run]`(본체 새 파일 `lib/memdb_dispatch.py`). `memdb health` 에 「배달원: 마지막 박동 · 안 배달된 일 N건 · 가장 오래 기다린 task#N M분」(범위마다)
- 배달원: 범위 잠금 · path 잠금, 시작 때 안 배달된 것부터, LISTEN + 5초, 박동 30초(`meta.dispatch_heartbeat:<범위>` — 값에 wake · mode · 깨울 수 있는 path), 쉬는 방만 깨움(urgent 바로 · normal 120초 묶음 · low 안 깨움 · 몰입 중이면 안 깨우고 urgent 는 허브에 「대기」 · 세션 없으면 쌓기만 · 30분 지나도 안 받으면 다시, 한 일에 3번까지), 허브에 끝남 묶음 한 줄. 끄면(SIGINT · SIGTERM) 제 박동을 지움
- 훅(UserPromptSubmit): 다른 세션 메시지의 첫 줄이 rc 머리면 모델 호출 없이 이 DB 의 일(rc_in, 가져감)로 넣고 한 줄(≤300자, 같은 글은 한 번). 한 줄 보고는 보낸 rc 일에 적기만 — 그 일을 보낸 곳(`reply_to`: `conf/transport` 주소, 없으면 보낸 세션의 훅이 추출 때 적은 SendMessage 주소)에서 온 것이고 메시지 전체가 보고 줄일 때만(인용된 보고 꼴 줄로 일을 끝내지 않음). rc 글 · 보고 안의 `task#N` 은 이 DB 의 신호로 보지 않음. 배달원이 넣은 입력 `[memdb 일 N건 — …]` 은 신호처럼 본문을 붙이고, 사람 입력으로 세지 않음(원문 추출 · 선주입 제외 — 설정과 상관없이 늘)
- 받는 곳 검사: 범위 파일의 `/**` 아래 path 는 그 폴더(라벨로 바뀐 이름도)나 이 DB 의 세션 기록이 있어야 받는다 — 오타 path 로 보낸 일이 open 으로 남지 않게. 없으면 거절하고 `--force` 안내. 첫 라벨이 이 기기 `MEMDB_WS_LABEL` 도 `ext` 도 아닌 path(DB 를 함께 쓰는 노트북 `lap.…`)는 이 기기 범위 파일로 보지 않고, 이 DB 에 세션 기록이 있거나 `--transport db` · `conf/transport` 의 db 줄로 적었으면 받는다(새 함수 `memdb_core.foreign_label`)
- 설치: `--write-claude-md` 를 다시 돌리면 이미 붙은 조각(begin … end)이 이 판과 다를 때 백업 뒤 그 자리만 바꾼다(전에는 「이미 있음」으로 넘어가 옛 판 규칙이 남았다). 끝 표시가 없으면 건드리지 않고 안내. **0.6 · 0.7 에서 올리는 사람은 `./install.sh --write-claude-md` 를 한 번 다시 돌린다**(손으로 붙였다면 옛 조각을 지우고 새 조각을 붙인다)
- 문서: [INSTALL-devbox.md](INSTALL-devbox.md) 6절 확인 단계에 `memdb topic add setup --path ws.room-a`(빈 토픽 사전에서 `wrap --topic setup` 이 멈추던 것)
- 설정(새 키): `MEMDB_TRANSPORT_FILE`(기본 `conf/transport`, 예시 `conf/transport.example`) · `MEMDB_WAKE_CMD`(배달원 명령 틀, `{path}` `{target}` `{text}` 셸 인용, 비우면 쌓기만) · `MEMDB_WAKE_TARGETS`(기본 `conf/wake_targets`, 예시 `conf/wake_targets.example`) · `MEMDB_CC_SOCKS`(기본 `/tmp/cc-socks`)
- 문서: [INSTALL-devbox.md](INSTALL-devbox.md) 10절 배달원(systemd 사용자 단위 · tmux, 명령 틀 · 깨울곳, 박동 확인) · 11절 transport, CLAUDE.md 규칙 조각에 「다른 기기」 · 「허브」 덩이
- 시험: `tests/test_rc_dispatch.py`(B48 rc 압축 글 · B51 transport · 받기 · 보고 · 보낸 곳 · 받는 곳 폴더 · B52 배달원 · B5 health)
- 되돌리기: 코드는 0.8.0 판으로. 스키마는 칸 · 색인 · 트리거만 더했으므로 그대로 두어도 0.8.0 코드가 돈다(트리거는 NOTIFY 만). 지우려면 `drop trigger tasks_notify on mem.tasks; drop function mem.tasks_notify(); drop index mem.tasks_ext_ref; alter table mem.tasks drop constraint tasks_priority_check, drop constraint tasks_transport_check, drop column priority, drop column transport, drop column batch_id, drop column woken_at, drop column wake_n, drop column waited_at, drop column wait_reported_at, drop column ext_ref, drop column reply_to;` · `delete from mem.meta where key like 'dispatch_heartbeat%'` · `update mem.meta set value = '0.8.0' where key = 'schema_version'`

## 0.8.0 — 세션 간 일 1단계: 같은 기기(task · who · 훅 한 줄)

설계 13절 1. 내장 메시지보다 토큰이 적게 — 본문은 DB 에 한 번, 깨우기는 내장 SendMessage 신호 한 줄, 답장 대신 DB.

- 스키마(멱등): `tasks.status` 를 `open · taken · done · failed · cancelled` 로(옛 `queued`·`sent` → `open`, `in_progress` → `taken` — 옛 검사 조건이 있을 때만 옮기고, 옛 일은 알림이 새로 나지 않게 `reported_at` · `delivered_at` 을 채움), 기본 `open`. `tasks` 칸 `from_session` · `taken_at` · `taken_session` · `delivered_at` · `delivered_session` · `finished_at` · `question` · `asked_at` · `reported_at` · `todo_id`(→ items), 부분 색인 `tasks_undelivered` · `tasks_unreported`. `sessions` 칸 `last_event` · `last_event_at` · `claude_pid` · `peer_addr`, 색인 `sessions_path`
- 명령: `memdb task put --to a[,b…] --title T [--body B|-] [--note N] [--urgent] [--path 보내는곳] < 본문`(본문은 note 하나, 수신자마다 task) · `--batch -`(JSON lines, 한 트랜잭션, 같은 본문은 note 하나). 출력은 수신자마다 한 줄 — 쉼이면 「깨울 때만 SendMessage to=uds:… 「task#12」」, 일하는 중이면 「깨우지 않음(다음 입력에 붙음)」, 세션이 없으면 「열면 상태 「받은 일」에 보임」. 보내는 곳은 이 세션의 path(처음 연 폴더 — cd 해도 그대로). 받는 곳이 범위 밖이면 거절(`--force`). `task take N [--max]`(받는 path 의 열린 할 일에 「task#N 진행 중(보낸곳 지시)」) · `task done N --result R|-`(길면 note) · `task fail` · `task ask N 질문` · `task show ID…`(여러 개 한 번에) · `task list [--to] [--from] [--status] [--open]` · `task send` · `task set`(예전 꼴). `memdb who [path] [--hours 72]` — 그 path 의 세션 · 쉼/일함/일함? · 마지막 활동 · SendMessage 주소 · 살아 있음(조상 claude pid)
- 훅: 턴 이벤트마다 `sessions.last_event(_at)`, SessionStart · UserPromptSubmit 때 조상 claude pid · 주소 `uds:<MEMDB_CC_SOCKS>/<pid>.sock`(시험 · 스크립트가 부르면 잡지 않음, env `MEMDB_CLAUDE_PID=0` 으로 끔). UserPromptSubmit(주입 대상): 받은 새 일 한 줄 `[memdb 일 N건 — …]`(≤300자, 한 번만), 다른 세션 메시지의 `task#N` · 「memdb 일」 신호면 그 일 본문(≤1500자)을 붙이고 가져감(신호가 일보다 먼저 닿으면 0.3초 뒤 한 번 더), 보낸 일의 끝남 · 질문 한 줄 `[memdb 일 끝 N건 — …]`(한 번만). SessionStart 상태에 보인 일은 다음 입력에 다시 안 붙음
- 상태(state): 「## 받은 일」은 안 가져간 일만, 새 절 「## 보낸 일 (진행 · 48시간 안 끝남)」(≤5줄)
- 고침: 닫힘 없는 `<private>` 가 그 뒤 **글 끝까지** 지워 wrap · 요약의 뒤 블록(예: `## 끝난 일`)이 사라지던 것 — 네 블록 글에서는 다음 제목 줄 앞까지만 가림(`redact(text, blocks=True)`)
- 시험: `tests/test_tasks.py`(C13W · C48 put · C49 take/done/fail/ask/show/list/who · C50 훅 한 줄)
- 되돌리기: `tasks.status` 값이 바뀌어 옛 코드의 `task send` · `task set queued` 가 안 된다 — 되돌리려면 `alter table mem.tasks drop constraint tasks_status_check; update mem.tasks set status = case status when 'open' then 'queued' when 'taken' then 'in_progress' when 'failed' then 'cancelled' else status end; alter table mem.tasks add constraint tasks_status_check check (status in ('queued','sent','in_progress','done','cancelled')); alter table mem.tasks alter column status set default 'queued'`, `update mem.meta set value = '0.7.0' where key = 'schema_version'`

## 0.7.0 — 비밀값 가림 · 미확인 뜻 후보 · 대체 후보와 위생 · SessionEnd 예산과 따라잡기

설계 12절.

- 스키마(멱등): `items.status` 에 `unconfirmed`(검사 조건을 DO 블록으로 바꿈), `sessions` 칸 `last_wrap_at` · `human_since_wrap` · `extract_cut` · `ended_at`, 색인 `items_session`, `mem.search` 에 인자 `p_unconfirmed boolean default false`(옛 10인자 꼴은 같은 트랜잭션에서 지우고 다시 만듦 — 위치 인자 10개 호출은 그대로)
- 비밀값 가림: `memdb_core.redact(text) → (글, {종류: 개수})` — `<private>…</private>`(여러 줄 · 닫힘 없으면 끝까지 · 백틱 안 태그 제외) → `[private 생략]`, PEM · `sk-ant-` · `sk-` · `ghp_`/`github_pat_` · `xox?-` · `AKIA` · `AIza` · JWT · Authorization/Bearer 값 · URL `user:pass@` · `password=`/`passwd:`/`pwd=`/`secret=`/`token=`/`api_key=`/`비밀번호:`/`패스워드=`/`암호:` 뒤 값(libpq DSN 포함) → `[가림:종류]`. 기준은 놓침이 오탐보다 나쁘다(단 일감 번호 · 해시 · uuid · 판 번호 · 설명 글은 안 걸림). 거는 곳: 원문 추출(Stop · SessionEnd · PreCompact), PostCompact 요약 · `wrap`, `add`, `note put` · `inbox put` · `task send` · `task set --result` · `done --result`, `import` · `retitle`, 훅 오류 로그 · `hook_events.note`. 새 명령 `memdb redact-scan [--path P] [--apply] [-n]`(표 · id · 종류 · 개수만, `--apply` 는 백업 뒤 제자리)
- 미확인 뜻 후보: 원문 추출이 사람 입력마다 `human_since_wrap` +1, wrap · PostCompact 블록이 0 으로(같은 턴 안 wrap 은 transcript 의 `memdb wrap` Bash 줄로 가름). SessionEnd · PreCompact · 따라잡기에서 3 이상이면 규칙(모델 호출 0)으로 `unconfirmed` 항목(한 세션 ≤10, 같은 글 한 번). 상태 꼬리 위 한 줄 「미확인 후보 N건(wrap 없이 끝난 세션) — memdb pending」(14일 안). 새 명령 `memdb pending` · `confirm ID [--kind]`(끝남이면 같은 제목 열린 할 일 닫음) · `dismiss ID…`. find · ask · 선주입 기본에서 빠짐(`find --all` 에서만)
- 대체 후보 · 위생: `add` · `wrap` 이 새로 넣은 결정 · 사실 · 할 일마다 같은 path · 같은 kind 의 제목 유사도 ≥0.45 상위 3건을 「대체 후보: #새 ↔ #옛 (0.62) 「옛 제목」 — memdb supersede 옛 새」 로(자동 대체 없음). PostCompact 는 상태 꼬리 위 한 줄. 새 명령 `memdb hygiene [--path] [--inbox]`. SessionStart 가 7일마다 분리된 백그라운드(`memdb_hook.py --bg hygiene`)로 범위 파일의 루트 path 마다 위생 보고를 inbox 에(볼 것이 있을 때만)
- SessionEnd 예산 · 따라잡기: SessionEnd 는 1.2초(env `…SESSIONEND_HOOKS_TIMEOUT_MS` 가 있으면 그 값 − 0.3초). 끝까지 못 가면 `extract_cut` 이 남고, 같은 path 의 다음 SessionStart 가 분리된 백그라운드(`--bg catchup`)로 최근 3일 안 세션을 마저 뽑음(끝난 세션이면 뜻 후보도). 백그라운드는 지금 python(`sys.executable`)으로 띄운다. 시험용 env `MEMDB_BG=off` · `MEMDB_HYGIENE_PATHS`
- 시험: `tests/test_memdb.py` C41–C46
- 되돌리기: 스키마는 그대로 두어도 옛 코드가 돈다(칸 · 인자만 더함). 지우려면 `drop function mem.search(ltree, text, text[], text[], date, int, date, boolean, text, int[], boolean)` 뒤 0.6.0 판 함수를 다시 만들고, `alter table mem.sessions drop column last_wrap_at, drop column human_since_wrap, drop column extract_cut, drop column ended_at; drop index mem.items_session;` · `update mem.items set status = 'invalid' where status = 'unconfirmed'` 뒤 검사 조건을 옛 5값으로, `update mem.meta set value = '0.6.0' where key = 'schema_version'`

## 0.6.0 — 설치 패키지

- 스키마: 같은 말 씨앗을 일반 기술 용어 15묶음으로 줄임(특정 제품 · 도구 이름 뺌), 끝에 `meta.schema_version = '0.6.0'`(다시 적용하면 갱신). 표 · 칸 · 함수는 0.5.0 과 같다
- 설정 일반화(`lib/memdb_config.py`): 설정 파일 `$MEMDB_HOME/conf/memdb.conf` 또는 환경 변수 하나로
  - 워크스페이스 최상위 폴더 → path 접두어: `MEMDB_WORKSPACE`(기본 `~/Workspace`) · `MEMDB_WS_LABEL`(기본 `ws`)
  - DB 접속: 고정 소켓 대신 libpq DSN `MEMDB_DSN`(소켓 · TCP 모두). `MEMDB_PGHOST` · `MEMDB_DBNAME` 으로 일부만 덮어쓸 수 있다. `memdb health` 는 비밀번호를 뺀 접속 설명을 보인다. 백업(`pg_dump`)도 같은 DSN
  - 범위 파일 `MEMDB_ROOTS_FILE`(기본 `conf/memdb_roots`)만 본다 — 예전 「주입 대상 path 목록」 파일과 내장 기본 범위는 뺐다. 파일이 없으면 아무 세션도 기록 · 주입하지 않는다
  - `MEMDB_INJECT=0` 이면 기록만(주입 없음)
  - 로컬 PostgreSQL 기동 스크립트는 선택(`MEMDB_PG_START`, 예시 `conf/pg-start.sh.example`). 비우면 띄우지 않는다
  - 백업 · 로그 폴더(`MEMDB_BACKUP_DIR` · `MEMDB_BACKUP_KEEP` · `MEMDB_LOG_DIR`), 원문 추출에서 뺄 입력 머리(`MEMDB_NOISE_PREFIXES`), CLI 를 돌릴 python(`MEMDB_PYTHON`)
- 토픽 사전: 내장 씨앗을 빼고 빈 사전으로 시작. `memdb topic seed` 는 `conf/topics.json`(`MEMDB_TOPICS_FILE`, 예시 `conf/topics.json.example`)을 읽는다
- 훅: `hooks/memdb_hook.py` 가 자기 위치에서 `lib/` 를 찾고 설정을 읽는다. 백업은 지금 python 으로 띄운다. 다른 개인 훅에 맞춘 입력 걸러내기는 설정으로 옮김
- 명령: `bin/memdb` 가 python 3.8 미만 · psycopg2 없음이면 `MEMDB_PYTHON` 으로 다시 띄운다. `memdb roots` 는 주입 켬/끔을 함께 보인다
- 설치: `install.sh`(사전 점검 python ≥3.8 · psycopg2 · psql · PostgreSQL ≥14 · ltree · pg_trgm · settings.json → 복사 → 설정 → DB · 스키마 → 훅 6개 병합 → 규칙 조각 출력 → health, `--dry-run` · `--home` · `--dsn` · `--workspace` · `--settings` · `--write-claude-md` · `--python` · `--no-db`), `uninstall.sh`(훅만 뺌, 설치 전 백업과 내용이 같으면 그 파일 그대로 되돌림, DB 는 `--drop-db --yes` 일 때만). CLAUDE.md 규칙 조각 `claude-md/memdb-rules.md`
- 시험: 모든 시험이 임시 DB(`claude_mem_kittest_*`, 끝나면 DROP) · 임시 워크스페이스 · 환경 변수 설정으로 돈다(`tests/kit_testlib.py`). 다른 개인 훅을 보던 시험은 뺐다. 새 시험: 설치 왕복(`test_install.py`), TCP DSN(`test_tcp.py`), 공개 전 점검(`test_scrub.py`)
- 되돌리기: `uninstall.sh` — 훅 등록만 되돌린다(파일 · DB 는 남는다)

## 0.5.2 — 상태 「지금 상태」 범위 · 범위 파일 심볼릭 링크

- 할 일이 없는 경로의 「지금 상태」(0.5.1 ①)에 다른 날 절이 섞이던 것: 파일 머리(첫 제목 앞 머리말 · 하나뿐인 `#` 문서 제목)는 기준 절로 쓰지 않음, 본문 빈 상위 제목으로 넓히는 규칙은 날짜 없는 절에만, 소절 범위의 날짜는 한 가지까지
- 범위 파일의 연 폴더나 줄이 심볼릭 링크면 판정이 갈리던 것 — 글자 그대로 · 링크를 푼 경로 둘 다로 판정

## 0.5.1 — 상태 주입 보완 · 범위 파일

- 할 일 · 결정 · 사실이 없는 경로: 「지금 상태」를 SESSION_SUMMARY 저장본 관례(파일 맨 위 절이 최신)로 넓힘 — 맨 위 절 + 소절(≤2500자)
- 최근 7일 안에 생긴 열린 할 일은 맨 위 「### 최근」 묶음으로 먼저, 「(트랙 없음)」 묶음도 활동 순서에 끼움
- 범위 파일 `conf/memdb_roots` 와 `memdb roots`

## 0.5.0 — 검색 토큰 최소화

- 스키마: `mem.synonyms`(같은 말), `sessions.injected_ids`, 함수 `mem.query_terms`(낱말 나누기 · 조사 · 어미 · 불용어 · 일감 번호 · 같은 말) · `mem.search`(AND → OR → 지난 기록+raw, 일감 번호 > 제목 > 본문 > 유사도 · kind · 최신) · `mem.re_escape`
- 명령: find 가 `mem.search` 를 씀, `memdb ask`(목록 + 1위 본문, ≤2000자), `memdb synonym`
- 훅(입력): 일감 번호 · 과거를 묻는 말 · 토픽 이름이 든 입력에 관련 항목 4건 선주입(≤600자, 같은 id 두 번 안 넣음, 300ms 한도)
- 상태: 여러 토픽 할 일은 한 번만, 빈 토픽 머리 없음, 「주의」 는 사실 제목만
- 고침: 일감 번호 + 다른 낱말로 단계 2·3 에 갈 때 점수가 NULL 이 되던 것, 불용어 · 어미가 명사를 지우던 것(「인가」 · 「이전」)

## 0.4.0 — 토픽 · 품질

- 스키마: `items.topics`, `mem.topics`(경로별 사전 · 별칭), `sessions.current_topic`
- 명령: `topics` · `topic add/alias/seed`, `--topic`, wrap 줄 앞 `[트랙]`, `backfill-topics`, `retitle`, `dedupe-todos`, find 단계 폴백
- 상태: 트랙별 묶음, 기한 · 답 대기 먼저, 「주의」 · 「하위 경로 최근」 절, 최근 요약의 현재 상태 줄, 결정 대체 시 경과 줄

## 0.3.x — 운영 전환

- 스키마: `sessions.last_inject_at`
- 명령: `memdb wrap`(네 블록), `memdb export`(DB → 마크다운), find 기본에서 raw 제외
- 훅: 경로별 주입, 응답 끝 · 세션 끝 원문 추출(동시 실행 잠금), 요약 뒤 첫 입력에 한 번 주입(세션 시작 훅이 요약 직후 훅보다 먼저 와 낡은 상태가 들어가던 것을 고침)
- 상태: 열린 할 일 20건, 같은 제목 합침, 「(오래됨)」 제외

## 0.2.0 — 첫 판

- 스키마: `items` · `sessions` · `tasks` · `inbox` · `notes` · `meta` · `hook_events`
- 명령: `add/find/show/state/done/supersede/invalid/note/task/inbox/import/backup/health`
- 훅: 기록만 — 요약 직전 원문 추출 + 요약 지시, 요약 직후 네 블록 저장
