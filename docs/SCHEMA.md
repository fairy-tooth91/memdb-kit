# memdb 표 문서 (스키마 `mem`)

- 기준판: **0.8.2** (0.7.0 비밀값 가림 · 미확인 뜻 후보 · 대체 후보와 위생 · SessionEnd 예산과 따라잡기, 0.8.0 세션 간 일(같은 기기), 0.8.1 다른 기기 rc · transport · 배달원). 판별 변경은 [CHANGELOG.md](CHANGELOG.md), 설계는 [DESIGN.md](DESIGN.md)
- 정의 원본: [`sql/schema.sql`](../sql/schema.sql) (멱등 — 여러 번 적용해도 됨). 이 문서와 다르면 schema.sql 이 맞다
- 접속: 설정 `MEMDB_DSN`(libpq DSN — 소켓 · TCP 모두). 예 `psql -d "host=/var/run/postgresql dbname=claude_mem"`
- 확장: `ltree`(경로), `pg_trgm`(한글 부분 일치 · 유사도)
- 현재 판 확인: `select value from mem.meta where key = 'schema_version';`

## 경로(path) 규칙

| 연 폴더 | path |
|---|---|
| `~/Workspace` (워크스페이스 최상위, 설정 `MEMDB_WORKSPACE`) | `ws` (설정 `MEMDB_WS_LABEL`) |
| `~/Workspace/proj` (프로젝트 루트) | `ws.proj` |
| `~/Workspace/proj/vpn/gw-install` (모듈) | `ws.proj.vpn.gw-install` |
| `/opt/other` (워크스페이스 밖) | `ext.opt.other` |

- 세션의 path 는 **연 폴더 그대로**(`CLAUDE_PROJECT_DIR`). 라벨에 못 쓰는 글자(점 · 공백 · 한글)는 `_`
- 찾기(`find` · `ask`)는 그 path 의 조상 + 자손을 보고, 입력 훅 선주입은 그 path 와 자손만, 상태(`state`)는 그 path 만 정확히 본다
- 상태 주입 대상 · 기록 범위는 아래 「범위 설정」

## 범위 설정 — `conf/memdb_roots`

한 줄에 폴더 하나. `#` 뒤는 주석, 빈 줄 무시. 끝이 `/**` 면 그 폴더와 그 아래 전부, 아니면 그 폴더만. `~` · `$HOME` 은 펼친다.

```
~/Workspace
~/Workspace/proj/**
```

- 훅은 세션 path(연 폴더 기준 ltree)가 덮일 때만 **기록**(sessions · 원문 추출 · 요약 블록)하고, 설정 `MEMDB_INJECT` 가 켜져 있으면(기본) **주입**(SessionStart · 입력 훅)도 한다. 주입은 연 폴더의 ltree 가 세션 path 와 같을 때만(하위 폴더에서 연 세션이 조상 상태를 받지 않게)
- 파일이 없거나 항목이 없으면 아무 세션도 대상이 아니다. `install.sh` 는 처음에 `<워크스페이스>/**` 한 줄로 만든다
- 심볼릭 링크: 연 폴더 · 각 줄을 **글자 그대로와 링크를 푼 경로 둘 다**로 본다
- 확인: `memdb roots` — 파일 내용, 줄마다 덮는 path 수(items) · 세션 수(sessions), 주입 켬/끔

## 표 한눈에

| 표 | 무엇 | 누가 쓰나 | 누가 읽나 |
|---|---|---|---|
| `items` | 기억 항목 전부(상태 · 결정 · 할 일 · 끝난 일 · 사실 · 이력 · 요약 · 원문) | 훅(원문 · 요약), 모델(`memdb wrap` · `add`), 가져오기 | `memdb find` · `state` · `ask`, 상태 주입 훅 |
| `topics` | 경로별 토픽(트랙) 사전 — 정식 이름 · 별칭 | `memdb topic add/seed` | 토픽 이름 풀기 |
| `sessions` | 세션별 상태(추출 위치 · 주입 시각 · 현재 트랙 · 선주입한 항목 · wrap 뒤 사람 입력 수 · 추출 끊김 · 끝난 때 · 마지막 턴 이벤트 · claude pid · SendMessage 주소) | 훅 · `memdb wrap` | 훅 · `memdb who` · `task put` |
| `synonyms` | 같은 말 표(도커 = docker …) | 씨앗(schema.sql) · `memdb synonym add` | 낱말 나누기(`mem.query_terms`) |
| `notes` | 긴 글(메시지에는 `note#번호` 만) | `memdb note put` | `memdb note get` |
| `tasks` | 다른 세션에 시키는 일(0.8.0 — 본문은 note, 깨우기는 신호 한 줄 · 0.8.1 다른 기기 rc · 배달원) | `memdb task put/take/done/fail/ask`, 입력 훅(가져감 · 붙인 때 · 알린 때) | `memdb task show/list` · `who`, 상태 주입(받은 일 · 보낸 일) · 입력 훅 한 줄 |
| `inbox` | 깨우지 않는 참고 알림 | `memdb inbox put` · 주 1회 위생 보고(`hygiene --inbox`) | 받는 세션의 다음 입력 때 훅 |
| `meta` | 판 · 마지막 백업 · 추출 · 오류 시각 | 명령 · 훅 | `memdb health` |
| `hook_events` | 훅이 언제 무엇을 했나 | 훅 | 점검 |

## mem.items

| 칸 | 형 | 기본 · 제약 | 뜻 |
|---|---|---|---|
| id | bigserial | PK | 항목 번호(`#123`) |
| path | ltree | not null | 어느 세션 · 프로젝트의 기억인가 |
| kind | text | 아래 8가지 | 종류 |
| status | text | 기본 `active`, 아래 6가지 | 상태 |
| title | text | ≤200자 | 한 줄 제목 — 찾기는 제목 일치를 먼저 본다. 제목 · 본문은 비밀값을 가린 뒤 넣는다(아래 「비밀값 가림」) |
| body | text | | 본문. 결정은 「이유 · 정한 사람 · 경과」, 끝에 「출처: 파일:줄」 |
| issue | text | | 이슈 트래커 일감 번호(`#10001`) |
| topics | text[] | 기본 `{}` | 토픽(트랙) 정식 이름들 — `mem.topics` 사전 기준 |
| happened_on | date | | 그 일이 있은 날 |
| created_at · updated_at | timestamptz | now() | 넣은 · 고친 시각 |
| superseded_by | bigint | → items.id | 대체한 항목 |
| session_id | text | | 넣은 세션(색인 `items_session`, 0.7.0) |
| source | text | | 출처(`파일:줄`, `transcript.jsonl:줄`, `migrate:…`, `PostCompact:…`) |
| hash | text | unique | 중복 방지 |

**kind**

| 값 | 뜻 | 주로 넣는 곳 |
|---|---|---|
| context | 그 시점의 「현재 상태」. path 마다 active 하나 | wrap · 요약 직후 훅 |
| decision | 결정(이유 · 정한 사람 · 경과) | wrap · 요약 · 이관 |
| todo | 할 일(open → done / superseded / invalid) | wrap · 요약 · 이관 |
| done | 끝낸 일과 결과 | wrap · 요약 · 이관 |
| fact | 고정 사실 · 안전 주의(금지 · 보존) | `add --kind fact` · 이관 |
| history | md HISTORY 의 절 | 가져오기 |
| summary | 요약문 원문 · md SUMMARY 의 절 · wrap 원문 | 요약 직후 훅 · wrap · 가져오기 |
| raw | 대화 원문 조각(사람 입력 · 바뀐 파일 · 명령) · md details 의 절 | 응답 끝 · 요약 직전 · 세션 끝 훅, 가져오기 |

**status**: `active`(기본) · `open`(열린 할 일) · `done` · `superseded`(대체됨, superseded_by 로 연결) · `invalid`(무효) · `unconfirmed`(0.7.0 — 미확인 뜻 후보, 아래)

**미확인 뜻 후보(`unconfirmed`, 0.7.0)**: wrap · 요약 블록 없이 사람 입력이 3개 이상 쌓인 세션이 끝날 때(SessionEnd) · 요약 직전(PreCompact) · 따라잡기 때, 마지막 wrap 뒤의 사람 입력(raw 「사람 입력:」)에서 **규칙으로**(모델 호출 0) 뽑은 줄. kind 는 규칙이 짐작한 것 — 끝남 꼴(`#번호 … 완료/닫아/끝`) → done, 금지 · 보존 꼴(하지 마 · 지우지 마 · 건드리지 마 · 금지) → fact, 결정 꼴(…로 하자/가자 · 진행해 · 정해 · A안 · B 로 · 추천대로) → decision, 할 일 꼴(해줘 · 까지 · 12/20 같은 날짜) → todo. 한 세션 최대 10건, 같은 글은 한 번(해시), source 는 그 입력의 `transcript.jsonl:줄`, 본문은 규칙 이름 + 원문 앞 600자.
- `find` · `ask` · 입력 훅 선주입은 어느 단계에서도 빼고 `find --all` 만 넣는다. 상태(`state`)는 주의 · 할 일 절에 넣지 않고 꼬리 위 한 줄 「미확인 후보 N건(wrap 없이 끝난 세션) — memdb pending」(14일 안 것만)
- 처리: `memdb pending [--path]` · `memdb confirm ID [--kind decision|todo|fact|done]`(할 일은 open, 그 밖 active — 끝남이면 같은 path 의 같은 제목 열린 할 일을 닫음) · `memdb dismiss ID…`(invalid)

**색인**: path(gist) · (kind, status, happened_on) · title · body(gin trgm) · source · topics(gin)

## mem.topics

| 칸 | 형 | 뜻 |
|---|---|---|
| path | ltree | 사전이 속한 경로. 자손 경로는 조상 사전을 쓴다(모듈은 그 프로젝트 사전). 씨앗: `memdb topic seed` 가 `conf/topics.json` 에서 |
| name | text | 정식 이름(예 `arch`) — PK(path, name) |
| aliases | text[] | 별칭(예 `아키텍처`, `설계`) — 대소문자 무시로 정식 이름으로 바뀐다 |
| description | text | 설명(HISTORY_<트랙>.md 첫 제목) |
| created_at | timestamptz | |

## mem.sessions

| 칸 | 뜻 |
|---|---|
| session_id | PK |
| path · cwd · transcript | 세션 경로 · 작업 폴더 · 대화 기록 파일 |
| started_at · last_seen_at | 시작 · 마지막 활동 |
| last_compact_at | 마지막 요약(요약 직후 훅이 적음) |
| last_extract_line | 대화 기록을 어디까지 원문으로 뽑았나(이어서 뽑기) |
| last_inject_at | 마지막 상태 주입(요약 뒤 한 번만 넣기) |
| current_topic | 최근 wrap 의 `--topic` |
| injected_ids | bigint[], 기본 `{}` — 입력 훅 선주입이 이 세션에 이미 넣은 항목 id(최근 200개, 같은 것 두 번 안 넣음). 요약(compact) 뒤 비움 |
| last_wrap_at | (0.7.0) 마지막으로 이 세션(또는 같은 path)에 wrap · 요약 블록이 들어온 때 — 뜻 후보는 이 뒤의 사람 입력에서만 뽑는다 |
| human_since_wrap | (0.7.0) integer, 기본 0 — 마지막 wrap/요약 블록 뒤 사람 입력 수. 원문 추출이 입력마다 +1(같은 commit), 그 path 의 `memdb wrap` · PostCompact 블록이 0 으로. 추출 묶음 안에 `memdb wrap` Bash 줄이 있고 그 wrap 이 이 세션을 0 으로 만들었으면(`last_wrap_at` ≥ 그 줄 시각 − 30초) 그 줄 뒤 입력 수로 둔다(같은 턴 안 wrap — 그 앞 입력은 wrap 뒤에 추출되어도 세지 않음). 3 이상이면 뜻 후보를 뽑는다 — 원천은 마지막 wrap 뒤 가장 최근 입력 이 수만큼 |
| extract_cut | (0.7.0) boolean, 기본 false — 원문 추출을 시작할 때 true, 파일 끝까지 읽고 끝나면 false(감시 타이머로 끝나면 true 로 남음). SessionEnd 는 추출 뒤 뜻 후보까지 끝나야 false — 뜻 후보를 시간으로 건너뛰거나 일부만 · 오류면 true 로 남는다. 같은 path 의 다음 SessionStart 가 최근 3일 안의 이런 세션을 백그라운드로 마저 뽑는다 |
| ended_at | (0.7.0) SessionEnd 훅이 돈 때 — 따라잡기가 끝난 세션이면 뜻 후보도 뽑는다 |
| last_event · last_event_at | (0.8.0) 마지막 턴 이벤트(SessionStart · UserPromptSubmit · Stop · SessionEnd — PreCompact · PostCompact 는 안 바꿈)와 그 시각. `memdb who` 의 쉼(Stop · SessionStart) · 일함(UserPromptSubmit 뒤 Stop 없음, 30분 넘으면 「일함?」) |
| claude_pid · peer_addr | (0.8.0) SessionStart · UserPromptSubmit 훅의 조상 claude 프로세스 pid(바로 위, 또는 셸 하나 건너 — 그 밖이면 안 적음, env `MEMDB_CLAUDE_PID` 로 시험)와 내장 SendMessage 주소 `uds:/tmp/cc-socks/<pid>.sock`(소켓이 있을 때만, env `MEMDB_CC_SOCKS`). 살아 있음 = 그 pid 가 claude 이고 그 pid 의 가장 최근 세션(/clear 뒤 옛 세션은 끝남) |

## mem.notes · mem.tasks · mem.inbox

- **notes**: id · path · title · body(길이 제한 없음) · created_at · session_id
- **tasks**(0.8.0): id · from_path · to_path · to_session · title · body(예전 것) 또는 note_id · status · urgent · created_at · updated_at · result, 그리고 from_session · taken_at · taken_session · delivered_at · delivered_session · finished_at · question · asked_at · reported_at · todo_id(→ items, 받는 path 의 「task#N 진행 중」 할 일). 색인 `tasks_undelivered`(to_path, status open · delivered_at null) · `tasks_unreported`(from_path, reported_at null)

| status | 뜻 | 바뀌는 때 |
|---|---|---|
| open | 받을 것(기본) | `task put` · `task send` |
| taken | 받는 세션이 가져감 — 받는 path 의 열린 할 일에 「task#N 진행 중(보낸곳 지시) — 제목」(todo_id) | `task take`, 신호(`task#N`)로 깨운 입력에 훅이 본문을 붙일 때, open 에서 바로 done/fail |
| done · failed | 끝남 · 못 함(result 한 줄, 길면 note) — 진행 중 할 일은 done · invalid. reported_at 을 비워 보낸 곳 다음 입력에 한 줄 | `task done` · `task fail` |
| cancelled | 보낸 쪽이 거둠(알림 없음) | `task set N cancelled` |

- 옛 값(0.7.0 까지 `queued` · `sent` · `in_progress`)은 0.8.0 schema 가 `open` · `open` · `taken` 으로 옮긴다
- **0.8.1 칸**

| 칸 | 뜻 |
|---|---|
| priority | `urgent` · `normal`(기본) · `low` — 배달원이 깨우는 방식(urgent 바로 · normal path 별 120초 묶음 · low 안 깨움). `urgent` 칸과 같이 맞춘다(`--urgent` = urgent) |
| transport | `db`(기본 — 본문은 이 DB) · `rc`(다른 기기로 압축 글을 보낸 일 — 보낸 쪽 DB, 끝남은 한 줄 보고 메시지로 옴) · `rc_in`(다른 기기에서 받은 압축 글을 넣은 일 — 받는 쪽 DB, 넣을 때 바로 가져감, 끝나면 한 줄 보고를 보냄). 받은 일 한 줄 · 상태 「받은 일」 · 배달원은 `db` 만, 보낸 쪽 한 줄 · 「보낸 일」은 `rc_in` 을 뺀다 |
| batch_id | 한 번의 put(여러 `--to` · `--batch`)의 묶음 번호(첫 id) — 배달원의 끝남 묶음 알림 단위 |
| woken_at · wake_n | 배달원이 받는 방을 깨운 때 · 횟수(깨운 뒤 30분 지나도 안 배달됐으면 다시 — 최대 3번, WAKE_MAX) |
| waited_at · wait_reported_at | urgent 인데 받는 방이 몰입 중이라 깨우지 않음(배달원) · 그것을 허브에 알린 때(배달원 입력 또는 허브 다음 입력의 `[memdb 일 끝 … task#N 대기(…)]`) |
| ext_ref · reply_to | rc_in 의 출처 `보낸주소|보낸path|보낸쪽 task 번호`(유일 색인 `tasks_ext_ref` — 같은 글 두 번 안 넣음) · rc_in: 한 줄 보고를 보낼 주소(메시지의 `from=`) · 보낸 rc 일: 보낸 주소(conf/transport 또는 보낸 세션 Stop 추출이 SendMessage 의 `to` 를 적음) — 보고는 이 주소에서 온 것만 적힘 |

- 트리거 `tasks_notify`: insert · status · question 이 바뀌면 `pg_notify('memdb_tasks', json{id, to, from, status, op})` — 배달원이 LISTEN 한다
- 붙임 · 알림(입력 훅, 주입 대상 path): `delivered_at` 이 비어 있는 open 일 → 받는 path 의 다음 입력에 한 줄 `[memdb 일 N건 — task#12 제목 · … → memdb task take ID]`(≤300자). 입력이 다른 세션 메시지(`<cross-session-message`)이고 `task#N`(또는 「memdb 일」) 신호면 그 일 본문(≤1500자)을 붙이고 가져감. `reported_at` 이 비어 있는 done · failed · 질문 → 보낸 path 의 다음 입력에 한 줄 `[memdb 일 끝 N건 — task#12 done: 결과 · task#13 질문: …]`(≤300자). 상태 주입에 보인 것도 붙인 · 알린 것으로 친다
- **inbox**: id · to_path · from_path · body 또는 note_id · created_at · delivered_at · delivered_session (`delivered_at` 이 비어 있으면 아직 안 붙음)

## mem.meta 의 키

| key | 뜻 |
|---|---|
| schema_version | 이 DB 의 판(CHANGELOG 기준) |
| last_backup | 마지막 백업 시각(세션 시작 훅이 24시간 넘으면 백업을 띄움) |
| last_extract | 마지막 원문 추출 시각 |
| last_error | 마지막 훅 오류 |
| last_hygiene_at | (0.7.0) 마지막 주 1회 위생 보고 — 7일 넘으면 SessionStart 가 백그라운드로 다시 돌린다 |
| hygiene_spawned_at · `catchup_spawned_at:<path>` | (0.7.0) 백그라운드를 띄운 때(1시간 · 1분 안에는 다시 띄우지 않음) |
| dispatch_heartbeat:<범위> | (0.8.1) 배달원 박동 — 범위마다 한 키(범위 없음은 `*`, 같은 범위는 잠금으로 하나만 돈다). 30초마다, value = `pid=… scope=… wake=on\|off targets=N mode=serve\|once paths=a,b`(paths = 그 배달원이 실제로 깨울 path: 깨울곳 있음 · 범위 안, wake=off 면 빈칸), updated_at = 시각. `task put` 은 박동 90초 안 · wake=on · mode=serve 인 배달원의 paths 에 든 방만 「배달원이 깨움」 한 줄로 묶는다. 상주가 끝나면(SIGINT · SIGTERM) 제 키를 지운다. 예전 한 키 `dispatch_heartbeat` 는 health 에만 보이고 put 은 보지 않는다. `memdb health` 「배달원:」 줄 |

## 세션 간 일 (0.8.0)

- 보내기: `memdb task put --to a[,b…] --title T < 본문` — 본문은 note 하나(가린 뒤), 수신자마다 task(같은 note). `--batch -` 은 JSON lines 여러 일(같은 본문은 note 하나). 출력 = 수신자마다 한 줄: 받는 path 의 세션이 쉬면 `SendMessage to=uds:… 「task#12」`(깨울 때만), 일하는 중이면 「깨우지 않음(다음 입력에 붙음)」, 세션이 없으면 「열면 상태 「받은 일」에 보임」
- 받기: 신호로 깨운 입력에는 훅이 본문을 붙이고 가져감 처리, 아니면 한 줄 → `memdb task take N`. 끝나면 `memdb task done N --result "한 줄"`(답장 메시지 대신), 못 하면 `task fail`, 결정이 필요하면 `task ask N 질문`
- 결과 보기: 보낸 path 의 다음 입력에 훅 한 줄, 상태 「## 보낸 일」(진행 · 48시간 안 끝남, ≤5줄), `memdb task show 12 13 …`(여러 개 한 번에)
- 받는 세션 고르기: `memdb who [path]` — 처음 연 폴더 기준(sessions.path), 최근 72시간, 살아 있음 · 쉼/일함 · SendMessage 주소
- 규칙 조각(CLAUDE.md 에 넣을 것): [../claude-md/memdb-rules.md](../claude-md/memdb-rules.md) 의 「세션 간 메시지」 덩이

## 다른 기기 · 배달원 (0.8.1)

- **전송 방식(transport)** — `conf/transport`(설정 `MEMDB_TRANSPORT_FILE`, 예시 `conf/transport.example`): 줄마다 `path접두 db|rc [SendMessage 주소]`, `#` 주석, 접두는 그 path 와 그 아래(가장 긴 접두가 이김). `task put --transport auto|db|rc`(기본 auto): 지정 → 그 값, conf 줄 → 그 값, 없으면 자동 — 이 DB 에 그 path 의 세션 기록이 있으면 db, 없어도 memdb 범위(주입 대상) 안이면 db, 둘 다 아니면 **거절**(오타와 다른 기기를 가를 수 없음 — `--transport rc` 로 적게 안내, 이 기기면 `--force`). rc 는 범위 검사를 하지 않는다(그 기기의 범위)
- **rc 보내기**: put 출력 = `task#12 → path · rc — 아래 글 그대로 SendMessage to=…` + 압축 글(머리 `[task#12 보낸path · 제목 · note#34]` + 본문, 머리 포함 ≤ `--rc-max`(기본 1,500자) — 줄 끝 · 빈 줄 · 겹친 공백을 걷고, 넘으면 요점(첫 줄 + 제목 · 글머리 · 번호 줄) → 앞에서 줄 단위로 자르고 끝에 `…(요점만 — 전체 N자는 보낸 쪽 note#34)`). 같은 본문의 rc 곳이 여럿이면 글은 한 번, 나머지는 「첫 줄만 바꿔」 한 줄씩
- **rc 받기**: 입력 훅(UserPromptSubmit)이 `<cross-session-message>` 안 첫 줄이 rc 머리인 글을 이 DB 의 일(transport rc_in, from_path = 머리의 path, to_path = 이 세션 path, 본문 note)로 넣고 바로 가져감(본문은 이미 그 세션 문맥에 있으므로 — 훅은 메시지를 바꿀 수 없음), 모델에게는 한 줄 `[memdb rc 일 task#45 넣음(가져감) — 끝나면 한 응답에서 memdb task done 45 --result "…" + SendMessage to=… 「[task#12 끝 — …]」 …]`(≤300자). 훅이 없는 곳은 `memdb task put --from-message [-|파일]`(글이 없으면 이 세션 transcript 의 가장 최근 rc 메시지 — 본문을 다시 쓰지 않게). 같은 글은 `ext_ref` 로 한 번만
- **한 줄 보고**: rc_in 일의 `task done` · `fail` · `ask` 출력 끝 줄 = `[task#12 끝|실패|질문 — 한 줄]`(≤200자, 12 = 보낸 쪽 번호). 이 DB 의 보낸 path 한 줄은 내지 않는다(reported_at). 보낸 쪽 입력 훅이 그 줄을 보면 rc 일에 적는다(done · failed + result, 질문은 question — 같은 질문은 다시 안 적음) — 메시지가 이미 문맥에 있으므로 덧붙이는 글 없음. 보고로 보는 메시지는 빈 줄을 뺀 모든 줄이 보고 꼴인 것만(rc 머리 글 본문 · 보통 글 안의 인용 줄은 아님). 훅이 없거나 돌지 않은 보고는 `memdb task put --from-message`(글이 없으면 transcript 의 보고 메시지 전부)로 적는다. rc 글 · 보고 안의 `task#N` 은 이 DB 의 신호로 보지 않는다
- **배달원** `memdb dispatch [--once] [--scope P] [--wake-cmd 틀] [--targets 파일] [--batch-s 120] [--done-every-s 600] [--tick 5] [--dry-run]`(본체 `lib/memdb_dispatch.py`, 모델 아님): 범위 잠금(advisory 7303) 하나만, 시작할 때 안 배달된 것부터, LISTEN `memdb_tasks` + 5초마다, 박동 30초
  - 깨우기(path 잠금 뒤 open · 안 배달 · 30분 안 안 깨운 것만 다시 봄 — 범위가 겹치는 배달원 둘이 차례로 두 번 깨우지 않게): `MEMDB_WAKE_CMD` 틀(`{path}` · `{target}` · `{text}` 를 셸 인용해 채움, 예 `tmux send-keys -t {target} -l {text} && tmux send-keys -t {target} Enter`, 설정 `MEMDB_WAKE_CMD`) + `conf/wake_targets`(설정 `MEMDB_WAKE_TARGETS`, 줄마다 `path 깨울곳`). 둘 중 하나라도 없으면 깨우지 않고 쌓기만(다음 입력 때 훅). 넣는 글 `[memdb 일 N건 — task#12 task#13]` — 받는 훅이 신호처럼 본문을 붙이고 가져감, 사람 입력으로 세지 않음(원문 추출 · 선주입 제외)
  - 방 상태(`memdb who` 와 같은 기준): 살아 있는(또는 끝남 기록 없는) 세션 중 하나라도 일함 → 몰입 중(안 깨움 — urgent 면 `waited_at`), 쉼 → 깨움, 세션 없음 → 쌓기만. 우선순위: urgent 바로 · normal 가장 오래된 안 깨운 일이 120초 되면 그 path 의 것을 한 번에 · low 안 깨움. 깨운 것은 30분 안에는 다시 안 깨움. 한 path 는 트랜잭션 advisory lock(7304) + 행 잠금으로 한 배달원만. 명령이 실패한 path 는 60초 뒤
  - 허브 알림: 보낸 path(허브)에 깨울곳이 있고 허브가 쉬면 `[memdb 일 끝 N건 — task#12 done: … · task#13 대기(…)]`(≤300자) 한 줄 — 실패 · 질문 · 대기는 바로, done 은 그 묶음(batch_id)이 다 끝났거나 끝난 지 10분이 지났을 때(그때 다른 안 알린 것도 함께). 알린 것은 reported_at · wait_reported_at. 허브가 일하는 중이면 넣지 않음(허브 다음 입력의 훅 한 줄)
  - 점검: `memdb health` 의 「배달원: 마지막 박동 … · 안 배달된 일 N건 · 가장 오래 기다린 task#N M분」(안 배달 = open · db · delivered_at 없음). 상주 없는 기기는 「기록 없음」. 배달원이 여럿이면 범위마다 「마지막 박동 …」을 ` / ` 로 잇는다

## mem.hook_events

id · at · event(SessionStart · UserPromptSubmit · Stop · PreCompact · PostCompact · SessionEnd · 0.7.0 부터 `bg-hygiene` · `bg-catchup`) · matcher(source · trigger) · session_id(백그라운드는 띄운 세션) · cwd · ok · ms · note(비밀값 가림)

## mem.synonyms (같은 말 표)

| 칸 | 뜻 |
|---|---|
| term | 낱말(소문자) — PK |
| canon | 묶음 대표 낱말(소문자). canon 이 같은 낱말끼리 같은 말 |

- 씨앗(schema.sql, 멱등 — 있으면 그대로) 15묶음, 일반 기술 용어만: 도커/docker · 레디스/redis · 엔진엑스/nginx · 포스트그레스/postgres/postgresql/pg · 디비/db · 게이트웨이/gateway/gw · 인증서/cert/certificate · 쿠버네티스/k8s/kubernetes · 깃/git · 패치/patch · 배포/deploy/release · 롤백/rollback · 방화벽/firewall · 로드밸런서/lb/loadbalancer
- 더하기: `memdb synonym add 낱말 canon`(멱등, canon 이 다른 묶음의 낱말이면 그 묶음으로) · 보기: `memdb synonym list [낱말]`

## 검색 함수 (훅 · 명령이 같은 것을 쓴다)

**`mem.query_terms(text)`** → `(ord, term, canon, alts text[], issue)` — 질문을 낱말로

- 공백 · 구두점으로 자른다(낱말 안의 `-` `_` `.` 은 둔다, 예 `tc-08`). 소문자로
- 끝의 어미(했지 · 됐나 · 었지 · 인가 · 관련 …)를 떼고, 조사(은 는 이 가 을 를 에 에서 으로 로 의 도 만 와 과 …)는 떼고 남는 것이 두 글자 이상일 때만 뗀다(두 번까지). 같은 말 표에 있는 낱말은 떼지 않는다
- 어미 「인가」 · 「인지」 는 명사(인가 = 허가, 인지)와 겹치므로 두 글자 이상 남을 때만 뗀다(「버그인가」 → 버그). 그래서 「인가」 · 「비인가」 · 「미인가」 · 「미인지」 는 그대로 낱말이고, 이때는 조사 「가」 도 떼지 않는다
- 불용어(지난번 · 그때 · 이전에 · 왜 · 언제 · 어떻게 · 뭐 · 그거 · 있잖아 · 그렇게 · 하는 · 이야 · 인지 …)와 한 글자 낱말은 버린다(같은 말 표의 한 글자 낱말 「깃」은 둔다). 「이전」 은 이관(서버 이전)일 수 있어 불용어가 아니다 — 「이전에」 만 버린다
- `#숫자` 는 일감 번호(`issue` = `'#숫자'`). 같은 말 표로 canon 을 정하고 canon 이 같은 낱말은 하나로(alts = 그 묶음 전부)
- 예: 「지난번 TLS 도커 점검 왜 실패로 떴었지?」 → tls · 도커(docker) · 점검 · 실패, 「#10002 어떻게 됐지」 → 일감 #10002

**`mem.search(p_path, p_query, p_kinds, p_topics, p_since, p_limit, p_until, p_history, p_scope, p_stages, p_unconfirmed)`** → `(id, happened_on, kind, status, path, topics, title, issue, stage, score, hits, topic_hits, total, kinds)`

- 단계: 1 = 모든 낱말(AND) → 0건이면 2 = 하나라도(OR, 낱말 둘 이상) → 그래도 0건이면 3 = 지난 기록(done · superseded · invalid) 포함 OR. 단계 1·2 는 `p_kinds` 가 null 이면 raw 를 빼고, 3 에서만 raw 포함. `p_kinds` 를 주면 모든 단계에서 그 kind 만(`memdb find` 는 늘 준다 — 기본은 raw 뺀 전부)
- 낱말 하나가 맞는다 = 제목 · 본문에 그 묶음 중 하나(대소문자 무시, 같은 말로 넓힌 세 글자 이하 영숫자는 낱말 경계에서만 — 「pg」가 upgrade 에 안 맞게), 또는 그 낱말이 `p_path` · 조상 사전의 토픽 이름 · 별칭이면 그 토픽을 가짐, `#숫자` 면 issue 칸 또는 제목 · 본문의 그 번호
- 순위(score): 일감 번호 일치(issue 칸 2 · 제목 1) ×1000 > 제목에 맞은 낱말 수 ×100 > 맞은 낱말 수 ×10 > 꼬리(similarity(제목, 낱말들) 0–1 + kind 가중치 decision · todo · done 0.5 > fact 0.4 > context 0.3 > history 0.2 > summary 0.1 > raw 0 + 최신 0–0.3). 같으면 happened_on · id 최신
- `p_scope`: `near`(기본, 조상 + 자손) · `down`(그 path 와 자손 — 선주입) · `all`. `p_history` 면 단계 1·2 도 모든 status. `p_stages` 를 주면 그 단계만(건수 세기용)
- `p_unconfirmed`(0.7.0, 기본 false): 미확인 뜻 후보(`unconfirmed`)는 기본으로 어느 단계에서도 뺀다. 참이면 넣는다(`memdb find --all`). 0.7.0 에서 이 인자를 더하며 옛 꼴(인자 10개)은 지웠다(인자를 위치로 10개 주는 옛 호출은 그대로 됨)
- `hits` = 글자 · 일감 번호로 맞은 낱말 수(토픽으로만 맞은 것은 `topic_hits`), `total` · `kinds` = 그 단계에서 맞은 전체 건수 · kind 별 건수(jsonb). 낱말은 앞 12개만. `issue` · `body` 가 null 이어도 `hits` · `score` 는 null 이 되지 않는다(단계 2·3 에서 일감 번호 + 다른 낱말로 찾을 때 issue 없는 행이 맨 위로 오던 것을 막음)
- 빈 질문이면 조건만으로 최신순 목록, 질문은 있는데 낱말이 다 걸러지면 0건
- 차례로 내려와 단계 3 에 오면 앞 단계가 훑은 범위(raw 아닌 active · open)는 이미 0건이므로 다시 훑지 않는다(결과 · total · kinds 는 같음)
- 색인: 본문 · 제목 정규식은 한국어 낱말에서 trgm 색인을 쓰지 못한다(정규식에서 한글 trigram 을 뽑지 못해 색인이 모든 행을 돌려줌 — EXPLAIN 확인). 그래서 검색은 path 범위를 순차로 훑는다
- 실측(항목 약 1.2만 건): 단계 1 에서 끝나면 50–80ms, 단계 2 까지 200–235ms, 0건으로 단계 3 까지 125–190ms. 선주입 한도(문장 하나 300ms) 안

**`mem.re_escape(text)`** — 정규식 특수 글자를 글자 그대로로(search 안에서 씀)

## 비밀값 가림 (0.7.0)

`memdb_core.redact(text) → (가린 글, {종류: 개수})` — 넣기 전에 모두 거친다: 원문 추출(Stop · SessionEnd · PreCompact — 사람 입력 · 바뀐 파일 · Bash 명령), PostCompact 요약문 · `memdb wrap`(`apply_blocks`), `add_item`(add · 블록 항목 · 뜻 후보), `note put` · `inbox put` · `task send` · `task set --result` · `done --result`, `import`(md 가져오기 — 제목 · 본문, 해시는 원래 글 기준이라 다시 가져와도 중복 없음) · `retitle`(새 제목), 훅 오류 로그 · `hook_events.note`. 읽기(주입)는 이미 가린 것만 있다. 0.7.0 전에 가져온 행은 `memdb redact-scan --apply` 로.

- `<private>…</private>`(여러 줄, 닫힘이 없으면 그 글 끝까지, 대소문자 무시) → `[private 생략]`. 백틱으로 감싼 `` `<private>` `` 는 태그를 말하는 글로 보고 시작으로 치지 않는다. 0.8.0: 네 블록 글(`wrap` · PostCompact, `redact(text, blocks=True)`)에서는 닫힘 없는 `<private>` 이 다음 제목 줄(`## …` · `**…**` 한 줄) 앞까지만 간다(뒤 블록이 사라지던 결함). 닫힌 쌍은 먼저 통째로
- 정형 비밀값 → `[가림:종류]`: PEM 블록(pem) · `sk-ant-`(anthropic) · `sk-`(openai, 16자 이상) · `ghp_`/`gho_`…/`github_pat_`(github) · `xox[bpasr]-`(slack) · `AKIA`/`ASIA`+16(aws) · `AIza`(google) · JWT `eyJ….….`(jwt) · `Authorization:` 값 · `Bearer` 뒤 값(bearer) · URL 의 `user:pass@` 의 pass(url) · `password=` · `passwd:` · `pwd=` · `secret=` · `token=` · `api_key=`/`API-Key:` · `access_key` · `client_secret` · `비밀번호:` · `패스워드=` · `암호:` 뒤 값과 libpq DSN 의 `password=…`(password — 열쇠 이름은 남기고 값만)
- 가리지 않는 것(시험으로 막음): 일감 번호 `#10001`, git 해시, uuid, `1.1.0-r2`, 「password」 낱말만 있는 문장, 값 자리가 `<…>` 나 백틱인 설명 글. 다시 돌려도 같다(멱등)
- 이미 들어간 글: `memdb redact-scan [--path P] [--apply] [-n 30]` — items · notes · inbox · tasks(+ path 를 안 주면 hook_events)에서 걸리는 행의 표 · id · kind · 종류별 개수만 보인다(값은 안 보임). `--apply` 면 먼저 `memdb backup` 을 받고 제자리에서 가린다(updated_at 은 그대로)

## 대체 후보 · 위생 보고 (0.7.0)

- **대체 후보**: `memdb add`(결정 · 사실 · 할 일) · `memdb wrap`(결정 · 할 일)이 새로 넣은 항목마다, 같은 path(조상 포함 안 함) · 같은 kind 의 active/open 항목 중 제목 `similarity` ≥ 0.45 상위 3건을 출력에 `대체 후보: #새 ↔ #옛 (0.62) 「옛 제목」 — memdb supersede 옛 새` 로 보인다(자동 대체 없음, wrap 은 출력 10줄 안에서). PostCompact(훅)는 출력하지 않고, 상태의 꼬리 위 줄에 「대체 후보 K건(요약에서 넣은 항목) — memdb hygiene」(3일 안에 요약이 넣은 것 중 후보가 있는 수)
- **`memdb hygiene [--path P] [--inbox]`**: P 와 그 아래의 비슷한 열린 할 일 쌍 · 비슷한 결정 쌍(둘 다 active, 같은 path · 유사도 ≥ 0.45, 상위 5쌍 + 수) · 90일 넘은 열린 할 일 수 · 14일 넘은 미확인 수. `--inbox` 면 보고 전체를 note 로, 그 path 의 inbox 에 한 줄(볼 것이 없으면 넣지 않음)
- **주 1회 자동**: SessionStart 가 `last_hygiene_at` 이 7일 넘었으면 분리된 백그라운드(`memdb_hook.py --bg hygiene SID`)로 루트 path(범위 파일 각 줄의 폴더)마다 `hygiene --inbox` 와 같은 일을 한다(아래 루트는 그 루트가 따로 — 예: 줄이 `~/Workspace` · `~/Workspace/team/**` 면 ws 는 ws.team 아래를 빼고). advisory lock 으로 하나만. 시험용 env `MEMDB_HYGIENE_PATHS`(쉼표 ltree), `MEMDB_BG=off`(띄우지 않음)

## 시간 예산 · 따라잡기 (0.7.0)

- SessionEnd 훅은 1.2초(env 이름이 `…SESSIONEND_HOOKS_TIMEOUT_MS` 로 끝나는 값이 있으면 그 값 − 0.3초, 0.3–1.9초) 안에서 원문을 뽑다가 끊긴다. 나머지 이벤트는 그대로(2초 상한)
- 끊긴 세션(`extract_cut`)은 같은 path 의 다음 SessionStart 가 분리된 백그라운드(`--bg catchup PATH SID`, path 마다 advisory lock)로 `last_extract_line` 다음부터 끝까지 뽑는다(최근 3일 안에 본 세션). 끝난 세션이면 뜻 후보도 뽑는다. 백그라운드는 훅 시간에 들어가지 않는다(SessionStart 는 띄우기만)

## 자주 쓰는 조회

```sql
-- 경로별 · 종류별 건수
select path, kind, status, count(*) from mem.items where path <@ 'ws.proj' group by 1,2,3 order by 1,2,3;
-- 열린 할 일 (트랙별)
select unnest(topics) t, count(*) from mem.items where path = 'ws.proj' and kind = 'todo' and status = 'open' group by 1 order by 2 desc;
-- 최근 훅 동작
select at, event, matcher, ok, ms, note from mem.hook_events order by id desc limit 20;
-- 검색(명령 · 훅과 같은 함수)
select id, stage, score, kind, title from mem.search('ws.proj', 'TLS 도커');
select * from mem.query_terms('#10002 어떻게 됐지');
-- 미확인 뜻 후보 · wrap 없이 쌓인 사람 입력 · 끊긴 추출
select id, kind, path, title from mem.items where status = 'unconfirmed' order by id desc limit 20;
select session_id, path, human_since_wrap, last_wrap_at, extract_cut, ended_at from mem.sessions order by last_seen_at desc;
-- 백그라운드(위생 · 따라잡기) 기록
select at, event, ok, note from mem.hook_events where event like 'bg-%' order by id desc limit 10;
```
