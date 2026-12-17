# devbox(상주 서버)에 설치하기

대상: 집 서버(devbox) 한 대에 PostgreSQL 과 memdb 를 두고, 그 서버의 Claude Code 세션(상주 방 여러 개)과 노트북 같은 다른 기기가 같은 DB 를 쓰는 구성. 순서대로 하면 된다. 명령은 Debian/Ubuntu 기준이고, RHEL 계열은 괄호 안.

```
노트북 ──(Tailscale, TCP 5432)──┐
                                ▼
devbox: Claude Code 상주 방들 ──(유닉스 소켓)──▶ PostgreSQL 16 (DB claude_mem)
        └ 훅(memdb_hook.py) · memdb 명령
```

## 1. 준비물 (devbox)

```bash
# PostgreSQL 16 + contrib(ltree · pg_trgm 이 들어 있다)
sudo apt install postgresql-16 postgresql-contrib-16          # (dnf install postgresql16-server postgresql16-contrib)
sudo systemctl enable --now postgresql                         # (RHEL: postgresql-16-setup initdb 먼저)
# python 3.8+ 와 psycopg2
python3 --version
python3 -m pip install --user psycopg2-binary                  # 또는 apt install python3-psycopg2
psql --version
```

확인: `python3 -c "import psycopg2; print(psycopg2.__version__)"` 가 숫자를 내야 한다. python 이 여러 개면 psycopg2 가 있는 쪽을 4절에서 `--python` 으로 준다.

## 2. DB 역할 만들기

Claude Code 를 돌리는 계정(아래 `me`)이 비밀번호 없이 소켓으로 붙게 한다(peer 인증).

```bash
sudo -u postgres createuser --createdb me
sudo -u postgres psql -c "select rolname, rolcreatedb from pg_roles where rolname='me'"
```

DB(`claude_mem`)와 확장은 4절 install 이 만든다. 확장을 만들 권한이 없다고 나오면 관리자로 한 번:

```bash
sudo -u postgres createdb -O me claude_mem
sudo -u postgres psql -d claude_mem -c "create extension if not exists ltree; create extension if not exists pg_trgm;"
```

## 3. 패키지 가져오기

`memdb-kit` 폴더를 devbox 의 `~/memdb-kit` 로 옮긴다(개인 저장소 clone, rsync, USB 무엇이든). `__pycache__/` 는 빼고 옮긴다.

```bash
cd ~/memdb-kit && ls install.sh uninstall.sh bin/memdb hooks/memdb_hook.py sql/schema.sql
```

## 4. 설치

```bash
cd ~/memdb-kit
./install.sh --dry-run --dsn "host=/var/run/postgresql dbname=claude_mem" --workspace ~/Workspace
./install.sh           --dsn "host=/var/run/postgresql dbname=claude_mem" --workspace ~/Workspace
```

- `--workspace` 는 상주 방들이 여는 폴더의 공통 상위. 그 아래 폴더가 `ws.<폴더>…` path 가 된다
- 하는 일: 사전 점검 → `conf/memdb.conf`(0600) · `conf/memdb_roots` 생성 → DB · 스키마 → `~/.claude/settings.json` 에 훅 6개 추가(먼저 백업) → CLAUDE.md 규칙 조각 출력 → `memdb health`
- 여러 번 돌려도 된다. 다른 훅 · 설정은 건드리지 않는다

CLAUDE.md 규칙: 출력된 조각을 `~/.claude/CLAUDE.md` 에 붙이거나 `--write-claude-md` 로 덧붙인다. 판을 올릴 때(새 판을 받은 뒤)도 `./install.sh --write-claude-md` 를 다시 돌린다 — 이미 붙은 조각(`<!-- memdb-kit:begin -->` … `<!-- memdb-kit:end -->`)이 다르면 백업 뒤 그 자리만 새 조각으로 바꾼다(조각 안에 손으로 넣은 줄은 백업 파일에만 남으니 조각 밖에 둔다). 손으로 붙였다면 옛 조각을 지우고 새 조각을 붙인다. 이미 쓰는 저장 · 로드 규칙(자동 저장 타이머 · 저장 스킬 · 로드 스킬)이 있으면 **범위 안 방에서는 쓰지 않는다**고 한 줄 넣는다. 두 방식이 함께 돌면 저장이 겹친다.

명령을 편하게: `ln -s ~/memdb-kit/bin/memdb ~/.local/bin/memdb`

## 5. 범위 정하기 — `conf/memdb_roots`

처음엔 `~/Workspace/**`(전부)로 만들어진다. 한 방부터 시작하려면 그 방 폴더만 남긴다.

```
# 상주 방 하나로 시작
~/Workspace/room-a
# 다 되면 전체
# ~/Workspace/**
```

`memdb roots` 로 줄마다 덮는 path · 세션 수를 본다. 범위 밖 방은 지금 방식 그대로 돈다.

## 6. 확인

```bash
memdb health                                  # PG 기동 · 백업 · 추출 · 훅 오류 수
cd ~/Workspace/room-a && claude               # 새 세션 첫 입력에 [memdb 상태 — ws.room-a …] 가 붙는지
```

세션 안에서 한 번(토픽 사전은 빈 채로 시작하므로 쓸 토픽을 먼저 그 path 에 넣는다 — `--path` 를 빼면 지금 폴더의 path 에 들어가 wrap 이 「모르는 토픽」으로 멈춘다. 씨앗 파일 `conf/topics.json` 이 있으면 `memdb topic seed` 로 한 번에):

```bash
memdb topic add setup --path ws.room-a
memdb wrap --path ws.room-a --topic setup <<'EOF'
## 현재 상태
- memdb 설치 확인 중
## 할 일
- 하루 써 보고 범위 넓히기
EOF
memdb state --path ws.room-a                  # 방금 넣은 것이 보이는지
memdb ask "설치 확인" --path ws.room-a
```

응답이 끝날 때마다 원문 추출이 되는지: 몇 턴 뒤 `memdb health` 의 「추출: 마지막」 시각이 바뀌는지 본다.

## 7. 상주 방에서 주의할 것

- **쉼 요약(idle compaction)은 켜 두는 쪽을 권한다.** 불규칙하게 깨어나는 방은 캐시가 자주 식어서, 큰 문맥을 그대로 두면 깨어날 때마다 다시 쓴다. 요약 직전 · 직후 훅이 쉼 요약에도 돌아 저장 · 상태 주입을 한다(공식 문서 기준)
- **자동 저장 타이머를 범위 안 방에서 끈다.** 남겨 두면 헛도는 턴이 그대로 남는다
- **방 사이 알림은 inbox 로.** `memdb inbox put --to ws.room-b --body "…"` 는 받는 방을 깨우지 않고, 그 방의 다음 입력에 붙는다. 긴 글은 `memdb note put` 뒤 번호만 보낸다
- **방에 일을 시킬 때는 task 로.** `memdb task put --to ws.room-b --title "…" < 본문` — 본문은 DB 에 한 번. 받는 방을 깨우는 것은 신호 한 줄(SendMessage 「task#N」) 또는 10절의 배달원
- 텔레그램 봇 같은 바깥 프로세스가 넣는 입력 머리가 있으면 `MEMDB_NOISE_PREFIXES` 에 넣어 원문 추출 · 선주입에서 뺀다

## 8. 예전 기록 가져오기 (있으면)

`claude-sessions/` 꼴(SESSION_SUMMARY.md · HISTORY_*.md · details/)의 마크다운이면:

```bash
memdb import ~/Workspace/room-a --dry-run
memdb import ~/Workspace/room-a
memdb backfill-topics --path ws.room-a
```

다른 꼴의 일지는 그대로 가져오지 못한다. 최근 상태만 `memdb wrap` 으로 한 번 넣는 것이 싸다.

## 9. 다른 기기(노트북)에서 같은 DB 쓰기

devbox 쪽:

```bash
# postgresql.conf — Tailscale 주소에서만 듣는다
listen_addresses = 'localhost,<devbox 의 tailscale 주소>'
# pg_hba.conf — Tailscale 대역 · 비밀번호(scram)
host  claude_mem  me_laptop  <tailscale-cidr>  scram-sha-256   # Tailscale 대역(CGNAT 100.64/10)
```

```bash
sudo -u postgres psql -c "create role me_laptop login password '…'; grant me to me_laptop;"
sudo systemctl reload postgresql
```

노트북 쪽:

```bash
echo "devbox:5432:claude_mem:me_laptop:비밀번호" >> ~/.pgpass && chmod 600 ~/.pgpass
./install.sh --no-db --dsn "host=devbox port=5432 dbname=claude_mem user=me_laptop sslmode=prefer" --workspace ~/Workspace
```

- `--no-db` 는 DB 를 만들지 않고 훅 · 설정만 놓는다
- 노트북의 path 가 devbox 와 겹치지 않게 `MEMDB_WS_LABEL=lap` 처럼 접두어를 달리 두면 기기별로 구분된다
- devbox 가 꺼져 있으면 훅은 2초 안에 그냥 넘어간다(그동안 기록은 빠진다)
- 이렇게 DB 를 함께 쓰는 노트북은 세션 간 일(task)에서도 같은 기기처럼 본다 — 노트북 세션이 한 번이라도 기록되면 `task put` 이 그 path 를 `db` 로 고르고 받는다(11절). 접두어가 다른 노트북 path(`lap.…`)는 devbox 의 범위 파일로 판정하지 않는다 — 노트북에서 아직 연 적 없는 방에 보내려면 `--transport db` 나 `conf/transport` 의 `lap db` 한 줄로 적는다(적으면 세션 기록 없이도 받는다). DB 를 네트워크로 열고 싶지 않으면 11절의 `rc` 를 쓴다

## 10. 배달원 — `memdb dispatch` (선택)

허브 세션(여러 방에 일을 나눠 주는 방)이 일마다 SendMessage 신호를 보내지 않게, 상주 스크립트가 대신 깨운다. 모델을 부르지 않는다.

- 허브는 `memdb task put --batch -` 한 번으로 넣기만 한다. 배달원이 살아 있고 그 방의 깨울곳이 있으면 put 출력이 「배달원이 깨움 · 신호 보내지 않음」으로 바뀐다
- 배달원은 `LISTEN memdb_tasks`(일 넣기 · 상태 바뀜마다 트리거가 알림) + 5초마다 한 번 본다. **쉬는 방만** 깨운다 — 그 방에 한 줄 `[memdb 일 N건 — task#12 task#13]` 을 넣으면 방의 훅이 본문을 붙인다(사람 입력으로 세지 않는다)
  - `urgent` 바로 · `normal`(기본) 방마다 120초 묶어서 · `low` 안 깨움(다음 입력 때 한 줄)
  - 방이 일하는 중(몰입)이면 깨우지 않는다 — urgent 면 허브에 「대기」 한 줄. 열린 세션이 없으면 쌓아 두기만(열면 상태 「받은 일」)
  - 깨웠는데 30분 지나도 안 받으면 다시, 한 일에 3번까지
- 끝남은 배달원이 허브에 묶어서 한 줄 `[memdb 일 끝 N건 — …]`(한 번의 put 이 다 끝났을 때 또는 10분마다, 실패 · 질문 · 대기는 바로). 허브가 일하는 중이면 넣지 않고 허브의 다음 입력 훅이 붙인다
- 같은 범위의 배달원은 하나만 돈다(DB advisory lock). 다시 띄우면 안 배달된 것부터 본다

### 10-1. 깨우는 방법 — `MEMDB_WAKE_CMD` 와 `conf/wake_targets`

배달원은 방에 입력을 넣는 방법을 모른다. **devbox 에서 이미 쓰는 「상주 방에 입력 넣기」 경로**(방을 띄운 tmux, 방 입력을 받는 봇 · 스크립트 등)를 명령 틀로 준다. 틀의 `{path}` · `{target}` · `{text}` 는 셸 인용해서 채운다(값 안의 `{…}` 는 다시 보지 않는다).

```bash
# conf/memdb.conf — 방마다 tmux 창 하나로 띄운 경우
MEMDB_WAKE_CMD="tmux send-keys -t {target} -l {text} && tmux send-keys -t {target} Enter"
# 이미 쓰는 입력 넣기 스크립트가 있으면 그것을(예시)
# MEMDB_WAKE_CMD="$HOME/bin/room-input {target} {text}"
```

`conf/wake_targets`(예시 [`conf/wake_targets.example`](../conf/wake_targets.example)) — 한 줄에 `path 깨울곳`. 깨울곳이 틀의 `{target}` 이 된다. 허브 path 도 적어 두면 끝남 묶음 줄을 허브에 넣는다. 여기 없는 방은 깨우지 않는다.

```
ws.hub        claude:hub
ws.room-a     claude:room-a
ws.room-b     claude:room-b
```

명령 틀 · 깨울곳 중 하나라도 없으면 배달원은 깨우지 않고 쌓기만 한다(박동에 `wake=off` — put 은 신호 방식 그대로 안내한다).

먼저 무엇을 할지만 본다:

```bash
memdb dispatch --once --dry-run          # 지금 깨울 방 · 허브 알림을 명령 글로만 보인다(DB 도 바꾸지 않음)
memdb dispatch --once                    # 한 번만 실제로(시험 · cron 용 — put 은 이것을 살아 있는 배달원으로 보지 않는다)
```

### 10-2. 상주시키기

systemd 사용자 단위(권장):

```ini
# ~/.config/systemd/user/memdb-dispatch.service
[Unit]
Description=memdb dispatcher

[Service]
ExecStart=%h/memdb-kit/bin/memdb dispatch
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now memdb-dispatch
loginctl enable-linger "$USER"             # 로그인하지 않아도 돌게(한 번)
journalctl --user -u memdb-dispatch -f     # 깨운 기록 · 실패 줄
```

- 방을 tmux 로 띄웠다면 같은 계정의 tmux 서버에 붙으므로 위 틀이 그대로 된다(다른 계정 · 다른 소켓이면 `tmux -S <소켓>` 을 틀에 넣는다)
- 범위를 나누려면 `ExecStart=… dispatch --scope ws.team` 처럼 단위를 여럿 둔다(범위마다 하나)
- 끌 때(SIGTERM)는 제 박동을 지운다 — put 이 곧바로 신호 방식으로 돌아간다

systemd 를 쓰지 않으면 tmux 창 하나에:

```bash
tmux new-session -d -s memdb-dispatch "$HOME/memdb-kit/bin/memdb dispatch"
```

### 10-3. 박동 확인

```bash
memdb health
# … 배달원: 마지막 박동 12-20 09:30:12(12초 전) pid=… scope=전체 wake=on targets=3 mode=serve · 안 배달된 일 0건
```

박동은 30초마다 쓰고, 90초 안이면 살아 있다고 본다. 멈췄으면 put 출력이 저절로 신호 방식(「SendMessage to=… 「task#N」」)으로 돌아간다 — 허브는 그 안내대로 한다.

## 11. 다른 기기와 일 주고받기 — transport (`db` | `rc`)

`memdb task put` 은 받는 path 마다 전송 방식을 고른다.

| 방식 | 언제 | 본문 | 끝남 |
|---|---|---|---|
| `db` | 같은 DB 에 붙은 기기(devbox 의 방들, 9절처럼 TCP 로 붙은 노트북) | DB(note) 에 한 번, 깨우기는 신호 한 줄 · 배달원 | 받는 쪽 `task done` → 보낸 쪽 다음 입력에 한 줄 |
| `rc` | DB 를 네트워크로 열지 않은 다른 기기 — Claude Code Remote Control 로 이어진 세션(SendMessage 주소가 있음) | put 이 압축 글 `[task#12 보낸path · 제목 · note#34]` + 본문(≤1,500자, 넘으면 요점 + 원본 note 번호)을 내고, 그 글을 **그대로** 보낸다 | 받는 쪽이 `task done` 과 함께 한 줄 보고 `[task#12 끝 — 결과]` 를 보내면 보낸 쪽 훅이 적는다 |

정하는 순서: `--transport db|rc`(지정) → `conf/transport` 의 가장 긴 접두 줄 → 자동(이 DB 에 그 path 의 세션 기록이 있거나 범위 파일 안이면 `db`). 아무것도 아니면 put 이 거절하고 `--transport rc` 를 안내한다(오타인지 다른 기기인지 모르므로).

`conf/transport`(예시 [`conf/transport.example`](../conf/transport.example)):

```
# path접두  방식  [SendMessage 주소]
ws          db
lap         rc   bridge:laptop        # 노트북(다른 기기) — 주소를 적어 두면 그 주소에서 온 보고만 적는다
```

- 받는 기기에도 memdb 가 있으면(자기 DB) 그쪽 훅이 압축 글을 모델 호출 없이 일(`rc_in`, 가져감)로 넣고 한 줄 안내를 붙인다. 훅이 없는 기기는 `memdb task put --from-message` 한 번(transcript 에서 읽음)
- 노트북의 path 접두를 devbox 와 다르게 두면(`MEMDB_WS_LABEL=lap`) `conf/transport` 한 줄로 가를 수 있다
- 고르는 기준: 9절(DB 공유)은 노트북도 상태 · 찾기를 devbox DB 로 하고 배달원이 깨울 수도 있다 — 대신 DB 를 Tailscale 에 연다. `rc` 는 DB 를 열지 않는 대신 일마다 압축 글 한 통 · 보고 한 통이 오간다(본문을 곳마다 다시 보냄)

## 12. 백업

```bash
memdb backup                                   # pg_dump, MEMDB_BACKUP_KEEP 개만 남긴다
crontab -e
# 매일 04:10
10 4 * * *  ~/memdb-kit/bin/memdb backup >> ~/memdb-kit/log/backup.log 2>&1   # MEMDB_HOME 기본 = 패키지 폴더
```

## 13. 되돌리기

```bash
systemctl --user disable --now memdb-dispatch   # 10절 배달원을 상주시켰으면 먼저(tmux 면 그 창을 닫는다)
./uninstall.sh                     # 훅만 뺀다(설치 전 settings.json 으로)
./uninstall.sh --drop-db --yes     # DB 까지(먼저 memdb backup)
```

CLAUDE.md 에 붙인 조각(`<!-- memdb-kit:begin -->` … `end`)과 사용자 단위 파일(`~/.config/systemd/user/memdb-dispatch.service`)은 손으로 뺀다.

## 14. 문제가 생기면

| 증상 | 볼 것 |
|---|---|
| 새 세션에 `[memdb 상태` 가 안 붙음 | `memdb roots`(그 폴더가 범위 안인가), `memdb health` 의 훅 오류, `~/.claude/settings.json` 의 SessionStart |
| `memdb: psycopg2 없음` | `--python` 으로 psycopg2 있는 python 지정, 또는 그 python 에 설치 |
| 노트북에서 접속 거부 | `pg_hba.conf` 줄 · `listen_addresses` · Tailscale 연결 · `~/.pgpass` 권한(600) |
| 훅이 느림 | `memdb health` 의 훅 시간, 서버 부하. 상한 2초를 넘으면 그 회차를 건너뛴다 |
| put 이 「배달원이 깨움」을 안 냄 | `memdb health` 의 배달원 박동(90초 안 · `wake=on` · `mode=serve`), `conf/wake_targets` 에 그 방 줄 · 배달원 `--scope` 안인가 |
| 배달원이 깨웠는데 방이 안 움직임 | `journalctl --user -u memdb-dispatch` 의 「깨우기 실패」 줄, `MEMDB_WAKE_CMD` 를 손으로 한 번 돌려 본다(`tmux send-keys …`) |
| put 이 「범위 밖」 · 「오타?」로 거절 | path 오타부터. 다른 기기면 `--transport rc` 또는 `conf/transport`, 이 기기의 아직 안 연 방이면 `--force` |
