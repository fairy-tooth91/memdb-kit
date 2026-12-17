# memdb 설계

코드 주석 · 시험의 「N절 M」 은 이 문서의 절 번호다. 표 · 함수의 정확한 정의는 [SCHEMA.md](SCHEMA.md) 와 `sql/schema.sql`, 판별 변경은 [CHANGELOG.md](CHANGELOG.md).

**목적**: Claude Code 세션의 기억(지금 상태 · 결정 · 할 일 · 끝난 일 · 사실)을 마크다운 파일 대신 PostgreSQL 에 두고, 훅이 저장 · 주입을 맡아 **모델의 도구 호출과 읽는 글자를 줄인다**. 비용의 대부분은 결과 글자보다 「모델 도구 호출 횟수」(호출마다 문맥 전체를 다시 읽음)라서, 세션 시작 · 요약 뒤 · 지난 일을 묻는 입력에 필요한 것이 0–1회 호출로 들어오게 한다.

**원칙**
- 훅은 어떤 오류에도 Claude Code 를 막지 않는다 — 늘 exit 0, 한 번 2초 안, 오류는 로그 한 줄
- 저장은 「시간」이 아니라 「일이 일어날 때」(응답 끝 · 요약 직전 · 요약 직후 · 세션 끝) 훅이 한다
- 모든 출력은 짧게: 목록은 한 줄씩(≤160자), 주입 글은 4000자 안
- 같은 글을 두 번 넣어도 늘지 않는다(해시 · 제목 비교 — 멱등)

---

## 0. 환경

- PostgreSQL 14 이상 + contrib 확장 `ltree`(경로) · `pg_trgm`(유사도). 같은 PC 의 소켓이든 다른 PC 의 TCP 든 libpq DSN 하나로 붙는다(설정 `MEMDB_DSN`)
- python 3.8 이상 + psycopg2. 표준 라이브러리 밖의 의존은 psycopg2 뿐
- 설정은 `lib/memdb_config.py` — 설정 파일 `$MEMDB_HOME/conf/memdb.conf` 또는 같은 이름의 환경 변수(환경 변수가 이긴다)

## 1. 스키마 (`sql/schema.sql`, 멱등, 스키마 이름 `mem`)

| 표 | 용도 |
|---|---|
| `items` | 기억 항목 전부 — kind: `context`(지금 상태) · `decision` · `todo` · `done` · `fact` · `history` · `summary`(요약 원문) · `raw`(대화 원문 조각), status: `active` · `open` · `done` · `superseded` · `invalid` · `unconfirmed`(12절 2) |
| `sessions` | 세션별 path · transcript · 추출 위치 · 마지막 요약 · 마지막 주입 · 현재 트랙 · 선주입한 id · wrap 뒤 사람 입력 수 · 추출 끊김 · 끝난 때(12절) · 마지막 턴 이벤트 · claude pid · SendMessage 주소(13절) |
| `topics` | 경로별 토픽(트랙) 사전(8절) |
| `synonyms` | 같은 말 표(10절 5) |
| `notes` · `tasks` · `inbox` | 긴 글 · 다른 세션에 시키는 일(13절 — 상태 · 우선순위 · 전송 방식, 트리거 `tasks_notify`) · 깨우지 않는 참고 알림 |
| `meta` · `hook_events` | 판 · 마지막 백업 · 추출 · 오류 시각 / 훅이 언제 무엇을 했나(조용한 고장 감시) |

**path 규칙**: 워크스페이스 최상위(`MEMDB_WORKSPACE`, 기본 `~/Workspace`) → `ws`(`MEMDB_WS_LABEL`), 그 아래 폴더마다 라벨 하나(`~/Workspace/proj/svc-a` → `ws.proj.svc-a`). 라벨에 못 쓰는 글자(점 · 공백 · 한글)는 `_`. 워크스페이스 밖은 `ext.…`. 세션의 path 는 **연 폴더 그대로**(`CLAUDE_PROJECT_DIR`), 그것이 없으면 cwd 에서 가장 가까운 `claude-sessions` 폴더를 가진 상위, 그런 상위도 없으면 cwd 그대로. `--path` 없는 CLI 명령도 같은 규칙(cwd 기준)이다.

## 2. 명령 (`bin/memdb`)

`add` · `find` · `ask` · `show` · `state` · `wrap` · `done` · `supersede` · `invalid` · `note put/get` · `task put/take/done/fail/ask/show/list` · `task send/set`(예전 꼴) · `who` · `dispatch` · `inbox put/take` · `pending` · `confirm` · `dismiss` · `hygiene` · `redact-scan` · `topics` · `topic add/alias/seed` · `synonym add/list` · `roots` · `import` · `export` · `retitle` · `dedupe-todos` · `backfill-topics` · `backup` · `health`. 목록은 한 줄씩 `#123 12-16 decision/active ws.proj  제목… [#10001] {arch}`(≤160자). `--path` 를 안 주면 cwd 로 정한다. DB 에 못 붙으면 기동 스크립트(설정 `MEMDB_PG_START`, 있을 때만)를 한 번 부르고 다시 시도, 그래도 안 되면 한 줄 오류 + 종료코드 1.

## 3. 가져오기 (`memdb import DIR…`)

예전 마크다운 저장본(`claude-sessions/` 폴더)을 제목(`#` · `##` · `###`) 단위로 항목 하나씩 넣는다. `.md` 만. 파일 종류별 kind: `SESSION_SUMMARY.md` → summary(날짜가 가장 늦은 절 하나는 context), `HISTORY_*.md` → history, `details/*` → raw. 제목의 날짜(`2026-12-15` · `12-15`)를 happened_on 으로, 없으면 상위 제목 날짜. 본문 첫 `#\d{5}` 를 issue 로. 출처 `파일:줄`, 해시로 다시 돌려도 중복 없음.

## 4. 훅 (`hooks/memdb_hook.py`, 이벤트는 stdin JSON 의 `hook_event_name`)

| 이벤트 | 하는 일 |
|---|---|
| SessionStart | sessions 갱신. source 가 startup · clear · resume 이고 주입 대상이면 `state`(≤4000자)를 additionalContext 로. 마지막 백업이 24시간 넘었으면 백그라운드 백업, 주 1회 위생 보고 · 끊긴 추출 따라잡기도 분리된 백그라운드로(12절 3 · 4) |
| PreCompact | transcript 에서 사람 입력 · 바뀐 파일 · Bash 명령 첫 줄을 raw 로 추출, stdout 으로 **요약 지시**(요약 끝에 네 블록) + 「항목 앞에 [트랙] — 이 경로의 트랙: …」 한 줄 |
| PostCompact | compact_summary 의 네 블록(`## 현재 상태` · `## 결정` · `## 할 일` · `## 끝난 일`)을 context · decision · todo · done 으로(7절 5) |
| UserPromptSubmit | 요약 뒤 첫 입력이면 state(7절 9), 지난 일을 묻는 입력이면 관련 항목 선주입(10절 3), inbox 알림, 받은 일 한 줄 · 신호로 깨운 입력이면 그 일 본문 · 보낸 일의 끝남 한 줄(13절), rc 글 · 한 줄 보고 처리(13절 2) — 합쳐 한 번에 |
| Stop · SessionEnd | PreCompact 와 같은 추출(출력 없음, 세션마다 하나만 — advisory lock). SessionEnd 는 시간 예산 1.2초, wrap 없이 끝났으면 뜻 후보(12절 2 · 4) |
| (모든 턴 이벤트) | sessions.last_event(쉼/일함) · claude pid · SendMessage 주소(13절 1) |

범위 밖 path 는 아무것도 하지 않는다(11절 3). 오류는 `$MEMDB_LOG_DIR/hook-errors.log` 한 줄 + `meta.last_error`.

## 5. 판정 기준 1–9 (시험 `tests/test_memdb.py` C1–C9)

1. schema 두 번 적용해도 오류 없음 2. add → find 로 찾힘(한글 두 글자 · 대소문자 부분 일치), done 은 기본 find 에 없고 `--history` 에 있음 3. find 한 줄 ≤160자 · 기본 5건 · 날짜 · 상태 4. state ≤4000자, 열린 할 일 포함 5. import 두 번 해도 항목 수 그대로, `.md` 아닌 파일 안 들어감 6. 훅 5종 exit 0 · hook_events 기록 · PreCompact 요약 지시 · PostCompact 네 블록 7. DB 가 없을 때 훅 exit 0 · 2초 안 · 오류 로그 한 줄 8. backup → dump 파일 · `pg_restore -l` · meta.last_backup 9. 주입을 끄면 SessionStart · UserPromptSubmit 출력 없음

## 6. 하지 않는 것

- 훅은 Claude Code 를 막지 않는다(차단 응답 · exit 2 를 쓰지 않음)
- 저장본 마크다운은 읽기만 한다(가져오기)
- 서버 설정(접속 허용 · 인증)은 바꾸지 않는다 — 접속 정보는 DSN 으로만 받는다

## 7. 운영 변경분

1. 주입 대상: 범위 파일(11절 3)에 덮이고 설정 `MEMDB_INJECT` 가 켜져 있을 때만
2. state 글 머리 `[memdb 상태 — <path> · <YYYY-MM-DD HH:MM>]`, 꼬리 `더 찾기: memdb find 낱말 · 본문: memdb show ID · 마무리: memdb wrap --path <path>` — 꼬리는 잘리지 않게 먼저 자리를 잡는다
3. 응답 끝(Stop) · 세션 끝(SessionEnd)에도 원문 추출. 한 세션의 추출은 advisory lock 으로 하나만, 못 잡으면 건너뜀(중복 · 누락 없음)
4. 사람 입력 추출에서 잡음 제외: `<command-name>` · `<command-message>` · `<local-command-stdout>` 로 시작하는 줄, 설정 `MEMDB_NOISE_PREFIXES` 로 시작하는 입력(다른 훅이 넣은 글)
5. 네 블록 파서는 `memdb_core.parse_blocks` · `apply_blocks` 로 — PostCompact 와 `memdb wrap` 이 같은 규칙. 제목 꼴이 조금 달라도(번호 · 굵게 · 쌍점 · 괄호 덧붙임) 받고, 끝내 못 알아보면 ok=false · 오류 로그로 드러낸다
6. 결함 고침: context X→Y→X 면 마지막 X 가 active · 「끝난 일」 30일 안 같은 제목은 다시 안 넣음 · inbox 한 번 ≤2000자 · issue 가 `#숫자` 꼴이 아니면 40자 · 백업 파일 이름에 초 · pid
7. find 기본은 raw 를 빼고 끝에 「(raw 에 N건 더 — --raw)」
8. `memdb export [--path P] [--since D]` — DB → 마크다운(되돌리기용)
9. 요약 뒤 주입 보완: 마지막 주입 뒤에 요약(PostCompact 의 `last_compact_at` 또는 transcript 끝 4MB 안의 `compact_boundary`)이 있었으면 다음 입력에 state 를 한 번(내보낸 뒤에야 `last_inject_at` 을 적는다 — 오류 · 시간 초과면 다음 입력에서 다시)
10. 판정 기준 10–17: 범위 · 주입 · 동시 추출 · wrap 멱등 · 결함 재현 · raw 제외 · export · 요약 뒤 주입(C10–C17)

## 8. 토픽(트랙) — 사전이 있는 태그

1. `items.topics text[]` + 경로별 사전 `topics(path, name, aliases, description)`
2. 이름 풀기 `resolve_topics`: 소문자 · 공백 무시로 그 path 와 **조상 path** 사전의 이름 · 별칭 → 정식 이름. 모르면 오류 + 가까운 이름 2개
3. 씨앗: `memdb topic seed` 가 `conf/topics.json`(예시 `conf/topics.json.example`)을 넣는다(멱등). 설명은 그 path 의 `claude-sessions/HISTORY_<이름>.md` 첫 제목. 패키지는 빈 사전으로 시작한다
4. wrap · PostCompact 블록 줄 앞 `[이름]` / `[a,b]` 이 토픽, 없으면 `--topic`(세션 `current_topic`) 기본, 모르는 이름은 트랙 없이 넣고 알림
5. PreCompact 요약 지시에 「항목 앞에 [트랙] — 이 경로의 트랙: …」(≤300자)
6. state: 열린 할 일을 트랙별로 — 30일 안 활동 트랙만 묶음(최근 4건), 나머지는 「그 밖: a 12 · b 5」 한 줄
7. `memdb backfill-topics`: 토픽 빈 항목을 출처 `HISTORY_<이름>` · SESSION_SUMMARY 절 제목의 사전 이름으로 채움(멱등)
8. find · state 줄 끝에 `{arch}`(자리가 있을 때만). 판정 기준 18–22(C18–C22)

## 9. 품질 개선

1. `memdb retitle`: 일반 머리말 제목(「현상」 「한 일」 「다음」 …)을 원본 파일의 상위 제목으로 「상위 제목 · 원래 제목 [#일감]」(≤150자, 멱등, 출처 줄 · 본문이 지금 파일과 맞을 때만). import 도 같은 규칙
2. find: AND 0건이면 OR, 그래도 0건이면 지난 기록(done · superseded · invalid), 순위는 제목 일치 > 본문 일치 > 최신, 끝에 kind 별 건수
3. `supersede OLD NEW` 에서 NEW 가 결정이면 본문 끝에 「경과: #OLD 제목 (날짜) → 바뀜」(멱등). 블록 줄의 「(처음 X → 바뀜)」 도 본문에
4. state 절 순서: 지금 상태(+ 최근 3일 요약의 「현재 상태」 줄) · 주의(제목에 금지 · 주의 · 지우면 안 · 보존 이 있는 사실 중 표시되는 할 일과 일감 번호 또는 낱말 3개 이상 겹치는 것, ≤3) · 열린 할 일(기한 → 답 대기 → 최신) · 최근 결정(14일, 「— 이유」 앞까지) · 받은 일 · 하위 경로 최근(48시간, ≤3). 넘치면 버리는 순서: 하위 경로 최근 → 그 밖 → 결정 → 주의 → (지금 상태 본문을 일정 길이까지) → 할 일 → 받은 일 → 지금 상태
5. `memdb dedupe-todos`: 같은 path · 같은 일감(또는 둘 다 없음) · 제목 2-gram 유사도 ≥0.6 인 열린 할 일은 오래된 쪽을 superseded. 판정 기준 24–28(C24–C28)

## 10. 검색 토큰 최소화

1. DB 함수 `mem.query_terms`(낱말 나누기 — 조사 · 어미 · 불용어 제거, `#숫자` 는 일감 번호, 같은 말 canon) · `mem.search`(AND → OR → 지난 기록+raw 단계, 일감 번호 > 제목 > 본문 > 유사도 · kind · 최신 순위). 훅과 명령이 같은 함수를 쓴다
2. `memdb ask "질문"`: 상위 5 목록 + 1위(비슷하면 2건) 본문, 결정은 이유 · 경과 줄 먼저, ≤2000자 — 호출 한 번으로
3. 입력 훅 선주입: 입력에 일감 번호(#4–6자리) · 과거를 묻는 말(지난번 · 저번 · 예전 · 그때 · 왜 그렇게 · 언제 · 어떻게 됐 · 했었 · 결정했 · 정했) · 토픽 이름이 있으면 그 path 와 자손에서 상위 4건을 `[memdb 관련 — 미리 찾음, 필요하면 memdb show ID]` 와 함께 ≤600자. 같은 id 는 두 번 안 넣고 요약 뒤에 비운다. 검색 statement_timeout 300ms
4. CLAUDE.md 규칙(`claude-md/memdb-rules.md`): 지난 일은 먼저 `[memdb 관련]` → 모자라면 `memdb ask` 한 번 → find/show
5. 같은 말 표 `mem.synonyms` — 씨앗은 일반 기술 용어(도커/docker · 레디스/redis · 포스트그레스/postgres/pg · 쿠버네티스/k8s · 배포/deploy …), `memdb synonym add 낱말 canon`
6. state 다듬기: 여러 토픽 할 일은 첫 토픽 묶음에만, 줄이 0개인 토픽 머리는 「그 밖」 줄로, 주의 후보는 사실의 **제목**만. 판정 기준 30–36(C30–C36)

## 11. 상태 보완 · 범위 설정

1. 할 일 · 결정 · 사실이 하나도 없는 경로(저장본만 가져온 곳)의 「지금 상태」는 SESSION_SUMMARY 저장본 관례(파일 맨 위 절이 최신)로 — 맨 위 절과 그 소절을 ≤2500자로, 날짜 있는 최신 context 가 거기 없으면 「그 앞: …」 한 줄
2. 최근 7일 안에 생긴 열린 할 일은 트랙과 상관없이 맨 위 「### 최근」 묶음(≤5)으로 먼저, 아래 묶음에서는 뺀다(한 번만). 「(트랙 없음)」 묶음도 다른 트랙처럼 활동 순서에 낀다
3. **범위 파일** `conf/memdb_roots`(설정 `MEMDB_ROOTS_FILE`): 한 줄에 폴더 하나, `#` 주석, 끝 `/**` 면 그 아래 전부. 덮이는 세션만 기록 · 주입한다. 파일이 없거나 항목이 없으면 아무 세션도 대상이 아니다. 연 폴더 · 줄은 글자 그대로와 심볼릭 링크를 푼 것 둘 다로 본다. `memdb roots` 로 확인. 판정 기준 37–39(C37–C39)

## 12. 비밀값 · 미확인 후보 · 대체 후보 · 시간 예산 (0.7.0)

1. **비밀값 가림** `memdb_core.redact(text) → (글, {종류: 개수})`: `<private>…</private>`(여러 줄, 닫힘 없으면 글 끝까지 — 네 블록 글에서는 다음 제목 줄 앞까지, 백틱 안 태그는 제외) → `[private 생략]`, 정형 비밀값(PEM · `sk-ant-` · `sk-` · `ghp_` · `xox?-` · `AKIA` · `AIza` · JWT · `Authorization`/`Bearer` 값 · URL `user:pass@` · `password=` 같은 열쇠 뒤 값 · DSN 비밀번호) → `[가림:종류]`. 기준은 **놓침이 오탐보다 나쁘다** — 앞머리가 정해진 꼴과 열쇠 뒤 값은 넓게 가리되, 일감 번호 · 해시 · uuid · 판 번호 · 설명 글(`password=<비밀번호>`)은 걸리지 않게 한다. 원문 추출 · 요약 · wrap · add · note · inbox · task · import · retitle · 훅 오류 로그 · hook_events 에 넣기 전에 모두 거친다. 이미 들어간 글은 `memdb redact-scan [--apply]`
2. **미확인 뜻 후보**: 원문 추출이 사람 입력마다 `sessions.human_since_wrap` +1, wrap · PostCompact 블록이 0 으로. SessionEnd · PreCompact · 따라잡기에서 3 이상이면 마지막 wrap 뒤 사람 입력에서 규칙(끝남 · 금지/보존 · 결정 · 할 일 꼴, 모델 호출 0)으로 `status='unconfirmed'` 항목(한 세션 ≤10, 같은 글 한 번). 상태 꼬리 위 한 줄 「미확인 후보 N건(wrap 없이 끝난 세션) — memdb pending」(14일 안). `pending` · `confirm ID [--kind]` · `dismiss ID…`. find · ask · 선주입 기본에서 빠짐(`find --all` 만). 같은 턴 안 wrap(transcript 의 `memdb wrap` Bash 줄) 앞 입력은 세지 않는다
3. **대체 후보 · 위생**: add · wrap 이 새로 넣은 결정 · 사실 · 할 일마다 같은 path · 같은 kind 의 active/open 중 제목 유사도 ≥0.45 상위 3건을 「대체 후보: #새 ↔ #옛 (0.62) 「옛 제목」 — memdb supersede 옛 새」 로 보인다(자동 대체 없음). PostCompact 는 상태 꼬리 위 한 줄. `memdb hygiene [--inbox]` — 비슷한 쌍 · 오래된 할 일 · 오래된 미확인. SessionStart 가 7일마다 분리된 백그라운드로 범위 파일의 루트 path 마다 inbox 에
4. **SessionEnd 예산 · 따라잡기**: SessionEnd 는 1.2초(환경 변수 `…SESSIONEND_HOOKS_TIMEOUT_MS` 가 있으면 그 값 − 0.3초). 끝까지 못 뽑으면 `extract_cut` 이 남고, 같은 path 의 다음 SessionStart 가 분리된 백그라운드(`--bg catchup`, path 마다 advisory lock)로 최근 3일 안 세션을 마저 뽑는다(끝난 세션이면 뜻 후보도). 판정 기준 41–46(C41–C46, 47 = 시험 전체)

## 13. 세션 간 일 시키기 (0.8.0 · 0.8.1)

비용 모형: 메시지 한 통 = 보내는 쪽 요청(문맥 재읽기 + 본문을 출력으로) + 받는 쪽 턴(문맥 재읽기 + 본문이 계속 남음) + 답장이면 한 번 더. 그래서 **본문은 DB 에 한 번, 깨우기는 한 줄, 답장 대신 DB**.

1. **같은 기기(0.8.0)**: `task put --to a,b,c < 본문` — 본문은 note 하나, 받는 곳마다 task. 출력 줄마다 받는 곳 상태: 쉼이면 「SendMessage to=uds:… 「task#12」」(깨울 때만), 일하는 중(몰입)이면 깨우지 않음, 세션이 없으면 상태 「받은 일」에. 받는 쪽 입력 훅은 새 일 한 줄 `[memdb 일 N건 — …]`, 신호로 깨운 입력이면 본문(≤1500자)을 붙이고 가져감. `take` · `done --result` · `fail` · `ask` → 보낸 쪽 다음 입력에 `[memdb 일 끝 …]` 한 줄(한 번만). `memdb who` — 처음 연 폴더 기준 세션 · 쉼/일함 · 주소(조상 claude pid 가 살아 있고 그 pid 의 가장 최근 세션만 살아 있음). 받는 곳은 범위 파일 안이어야 한다(`/**` 아래면 그 폴더나 세션 기록이 있어야 — 오타 path 가 open 으로 남지 않게, `--force` 로 넘김). 판정 기준 48–50
2. **다른 기기 · transport(0.8.1)**: 받는 path 마다 `db`(같은 DB) | `rc`(다른 기기 — Remote Control). 지정 → `conf/transport` 가장 긴 접두 → 자동(세션 기록 · 범위 안이면 db, 아니면 거절하고 rc 안내). rc 는 압축 글 `[task#12 보낸path · 제목 · note#34]` + 본문(≤1500자, 넘으면 요점 + 원본 note)을 그대로 보내게 하고, 받는 쪽 훅이 그 글을 자기 DB 의 일(`rc_in`, 가져감)로 넣는다. 끝나면 받는 쪽이 한 줄 보고 `[task#12 끝|실패|질문 — …]`(≤200자)를 보내고 보낸 쪽 훅이 적는다 — 보낸 곳(`reply_to`: conf 주소 또는 보낸 세션의 SendMessage 주소)에서 온 것만, 메시지 전체가 보고 줄일 때만. 판정 기준 51
3. **허브 배달원(0.8.1)** `memdb dispatch`(본체 `lib/memdb_dispatch.py`, 모델 아님): 트리거 `tasks_notify` 의 `LISTEN memdb_tasks` + 5초마다. 쉬는 방만 `MEMDB_WAKE_CMD` 틀 + `conf/wake_targets` 로 `[memdb 일 N건 — task#…]` 한 줄을 넣어 깨운다(urgent 바로 · normal 120초 묶음 · low 안 깨움 · 몰입 중이면 안 깨우고 urgent 는 허브에 「대기」 · 세션 없으면 쌓기만 · 30분 지나 다시, 한 일에 3번까지). 허브에는 끝남 묶음 한 줄(묶음 다 끝남 · 10분 · 실패 · 질문 · 대기는 바로, 허브가 일하면 안 넣음). 범위 잠금 · path 잠금으로 겹치지 않게, 박동 30초(`meta.dispatch_heartbeat:<범위>`). put 은 박동 90초 안 · 깨울 수 있는 path 일 때만 「배달원이 깨움 · 신호 보내지 않음」. 배달원이 넣은 입력은 사람 입력으로 세지 않는다. 판정 기준 52(C52), `memdb health` 「배달원:」 줄
4. CLAUDE.md 규칙: `claude-md/memdb-rules.md` 의 「세션 간 메시지」 세 덩이(같은 기기 · 다른 기기 · 허브)
