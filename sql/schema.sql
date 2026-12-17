-- memdb 세션 기억 스키마 (설계 docs/DESIGN.md 1절 — 주석의 「N절」은 그 문서의 절 번호)
-- 멱등: 여러 번 적용해도 오류 없음. PostgreSQL 14 이상 + 확장 ltree · pg_trgm(contrib).
-- 적용: psql -d "<DSN>" -v ON_ERROR_STOP=1 -f schema.sql   (install.sh 가 한다)

create extension if not exists ltree;
create extension if not exists pg_trgm;

create schema if not exists mem;

-- 긴 내용 (메시지에는 note id 만 보낸다)
create table if not exists mem.notes (
    id          bigserial primary key,
    path        ltree,
    title       text not null,
    body        text not null,
    created_at  timestamptz not null default now(),
    session_id  text
);

-- 맥락 · 한 일 · 할 일 · 결정 · 이력 · 사실 · 요약 · 원문
create table if not exists mem.items (
    id            bigserial primary key,
    path          ltree not null,
    kind          text not null
                  check (kind in ('context','done','todo','decision','history','fact','summary','raw')),
    status        text not null default 'active'
                  check (status in ('active','open','done','superseded','invalid','unconfirmed')),
    title         text not null check (char_length(title) <= 200),
    body          text,
    issue         text,                 -- 예 '#10001', 없으면 null
    happened_on   date,                 -- 그 일이 있은 날
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now(),
    superseded_by bigint references mem.items(id) on delete set null,
    session_id    text,
    source        text,                 -- '파일:줄' 또는 'transcript.jsonl:줄'
    hash          text unique           -- 중복 방지
);

create index if not exists items_path_gist      on mem.items using gist (path);
create index if not exists items_kind_status_on on mem.items (kind, status, happened_on);
create index if not exists items_title_trgm     on mem.items using gin (title gin_trgm_ops);
create index if not exists items_body_trgm      on mem.items using gin (body gin_trgm_ops);
create index if not exists items_source         on mem.items (source);

-- 12절 2 (0.7.0): status 'unconfirmed'(wrap 없이 끝난 세션에서 규칙으로 뽑은 뜻 후보 — memdb pending · confirm · dismiss).
-- 이미 있는 DB 의 status 검사 조건에 'unconfirmed' 가 없으면 바꾼다(멱등)
do $do$
begin
    if exists (select 1 from pg_constraint
                where conrelid = 'mem.items'::regclass and conname = 'items_status_check'
                  and pg_get_constraintdef(oid) not like '%unconfirmed%') then
        alter table mem.items drop constraint items_status_check;
    end if;
    if not exists (select 1 from pg_constraint
                    where conrelid = 'mem.items'::regclass and conname = 'items_status_check') then
        alter table mem.items add constraint items_status_check
            check (status in ('active','open','done','superseded','invalid','unconfirmed'));
    end if;
end
$do$;

-- 12절 2: 세션의 사람 입력 원문(raw) · 뜻 후보를 세션으로 찾는다
create index if not exists items_session        on mem.items (session_id) where session_id is not null;

-- 8절 1: 토픽(트랙) — 항목마다 여러 개, 이름은 경로별 사전(mem.topics)의 정식 이름
alter table mem.items add column if not exists topics text[] not null default '{}';
create index if not exists items_topics_gin     on mem.items using gin (topics);

-- 8절 1: 토픽 사전. path 와 그 조상 path 의 사전으로 이름 · 별칭을 푼다(memdb_core.resolve_topics).
-- 씨앗은 `memdb topic seed`(멱등) 가 conf/topics.json 에서 넣는다 — 설명을 HISTORY_<트랙>.md 첫 제목에서 읽어야 해서
-- SQL 에 두지 않는다. 패키지는 빈 사전으로 시작한다.
create table if not exists mem.topics (
    path        ltree not null,
    name        text not null,
    aliases     text[] not null default '{}',
    description text,
    created_at  timestamptz not null default now(),
    primary key (path, name)
);
create index if not exists topics_path_gist on mem.topics using gist (path);

-- 세션 상태
create table if not exists mem.sessions (
    session_id        text primary key,
    path              ltree,
    cwd               text,
    transcript        text,
    started_at        timestamptz not null default now(),
    last_seen_at      timestamptz,
    last_compact_at   timestamptz,
    last_extract_line integer not null default 0   -- 요약 직전 추출이 어디까지 읽었나
);

-- 7절 9: 마지막으로 상태를 주입한 때(요약 뒤 UserPromptSubmit 보완 주입 판단용)
alter table mem.sessions add column if not exists last_inject_at timestamptz;

-- 8절 4: 최신 `memdb wrap --topic` 값(PostCompact 블록 줄의 기본 토픽)
alter table mem.sessions add column if not exists current_topic text;

-- 10절 3: 입력 훅 선주입이 이 세션에 이미 넣은 항목 id(최근 200개). 요약(compact) 뒤에 비운다
alter table mem.sessions add column if not exists injected_ids bigint[] not null default '{}';

-- 12절 2 (0.7.0): wrap 안 한 세션의 안전망. 원문 추출이 사람 입력마다 +1, 그 path 의 wrap · PostCompact 블록이 0 으로
alter table mem.sessions add column if not exists last_wrap_at timestamptz;
alter table mem.sessions add column if not exists human_since_wrap integer not null default 0;
-- 12절 4 (0.7.0): 추출이 시간 예산으로 끝까지 못 갔나(추출을 시작할 때 true, 파일 끝까지 읽고 끝나면 false —
-- 감시 타이머로 죽어도 true 로 남는다). SessionStart 의 따라잡기가 이 세션들을 마저 뽑는다
alter table mem.sessions add column if not exists extract_cut boolean not null default false;
-- 12절 4: SessionEnd 훅이 돈 때(끝난 세션)
alter table mem.sessions add column if not exists ended_at timestamptz;
-- 13절 1 (0.8.0): memdb who — 마지막 턴 이벤트(SessionStart · UserPromptSubmit · Stop · SessionEnd)와 그 시각으로
-- 쉼/일함을 가르고, 훅의 조상 claude 프로세스 pid · 내장 SendMessage 주소(uds:/tmp/cc-socks/<pid>.sock)를 적는다
alter table mem.sessions add column if not exists last_event    text;
alter table mem.sessions add column if not exists last_event_at timestamptz;
alter table mem.sessions add column if not exists claude_pid    integer;
alter table mem.sessions add column if not exists peer_addr     text;
create index if not exists sessions_path on mem.sessions (path);

-- 다른 세션에 시키는 일
create table if not exists mem.tasks (
    id          bigserial primary key,
    from_path   ltree,
    to_path     ltree not null,
    to_session  text,
    title       text not null,
    body        text,
    note_id     bigint references mem.notes(id) on delete set null,
    status      text not null default 'open'
                check (status in ('open','taken','done','failed','cancelled')),
    urgent      boolean not null default false,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    result      text
);

create index if not exists tasks_to_status on mem.tasks using gist (to_path);
create index if not exists tasks_status    on mem.tasks (status);

-- 13절 (0.8.0): 세션 간 일 시키기 — 본문은 note 하나(여러 수신자가 같은 note 를 가리킴), 깨우기는 내장 SendMessage 신호 한 줄.
-- 상태: open(받을 것) → taken(받는 세션이 가져감) → done · failed (cancelled 는 보낸 쪽이 거둠).
-- 옛 값(queued · sent · in_progress)은 open · open · taken 으로 옮긴다(멱등 — 옛 검사 조건이 있을 때만)
alter table mem.tasks add column if not exists from_session      text;          -- 보낸 세션
alter table mem.tasks add column if not exists taken_at          timestamptz;
alter table mem.tasks add column if not exists taken_session     text;          -- 가져간 세션
alter table mem.tasks add column if not exists delivered_at      timestamptz;   -- 받는 path 세션에 한 줄(또는 본문)로 붙인 때
alter table mem.tasks add column if not exists delivered_session text;
alter table mem.tasks add column if not exists finished_at       timestamptz;   -- done · failed · cancelled 된 때
alter table mem.tasks add column if not exists question          text;          -- task ask 의 질문(마지막 것)
alter table mem.tasks add column if not exists asked_at          timestamptz;
alter table mem.tasks add column if not exists reported_at       timestamptz;   -- 보낸 path 에 끝남 · 질문을 알린 때
alter table mem.tasks add column if not exists todo_id           bigint references mem.items(id) on delete set null;
do $do$
begin
    if exists (select 1 from pg_constraint
                where conrelid = 'mem.tasks'::regclass and conname = 'tasks_status_check'
                  and pg_get_constraintdef(oid) like '%queued%') then
        alter table mem.tasks drop constraint tasks_status_check;
        update mem.tasks set status = case status when 'in_progress' then 'taken'
                                                  when 'queued' then 'open' when 'sent' then 'open' else status end
         where status in ('queued', 'sent', 'in_progress');
        update mem.tasks set finished_at = updated_at where status in ('done', 'cancelled') and finished_at is null;
        -- 옛 일에 대해 끝남 알림을 새로 내지 않게
        update mem.tasks set reported_at = now(), delivered_at = coalesce(delivered_at, now()) where reported_at is null;
    end if;
    if not exists (select 1 from pg_constraint
                    where conrelid = 'mem.tasks'::regclass and conname = 'tasks_status_check') then
        alter table mem.tasks add constraint tasks_status_check
            check (status in ('open', 'taken', 'done', 'failed', 'cancelled'));
    end if;
end
$do$;
alter table mem.tasks alter column status set default 'open';
-- 받는 path 의 아직 안 붙인 일 · 보낸 path 의 아직 안 알린 끝남(훅이 입력마다 본다)
create index if not exists tasks_undelivered on mem.tasks (to_path) where status = 'open' and delivered_at is null;
create index if not exists tasks_unreported  on mem.tasks (from_path) where reported_at is null;

-- 13절 2단계 (0.8.1): 다른 기기(Remote Control) · transport · 허브 배달원(dispatcher)
--   priority  urgent(바로 깨움) · normal(방이 쉬면 path 별 120초 묶음) · low(안 깨움 — 다음 입력 때 한 줄). urgent 칸과 같이 맞춘다
--   transport db(본문은 이 DB) · rc(다른 기기로 압축 본문을 보낸 일 — 보낸 쪽 DB, 끝남은 한 줄 보고 메시지로) ·
--             rc_in(다른 기기에서 받은 압축 본문을 이 DB 에 넣은 일 — 받은 쪽 DB, 끝나면 한 줄 보고를 보낸다)
--   batch_id  한 번의 put(여러 --to · --batch)으로 넣은 일 묶음(첫 id) — 배달원의 「끝남 묶음 알림」 단위
--   woken_at · wake_n  배달원이 받는 방을 깨운 때 · 횟수. waited_at · wait_reported_at  urgent 인데 방이 몰입 중이라
--             깨우지 않고 허브에 「대기」 한 줄로 알릴 것 · 알린 때
--   ext_ref · reply_to  rc_in 의 출처(보낸 쪽 주소 | path | task#N — 같은 메시지를 두 번 넣지 않게) · 한 줄 보고를 보낼 주소
alter table mem.tasks add column if not exists priority         text not null default 'normal';
alter table mem.tasks add column if not exists transport        text not null default 'db';
alter table mem.tasks add column if not exists batch_id         bigint;
alter table mem.tasks add column if not exists woken_at         timestamptz;
alter table mem.tasks add column if not exists wake_n           integer not null default 0;
alter table mem.tasks add column if not exists waited_at        timestamptz;
alter table mem.tasks add column if not exists wait_reported_at timestamptz;
alter table mem.tasks add column if not exists ext_ref          text;
alter table mem.tasks add column if not exists reply_to         text;
do $do$
begin
    if not exists (select 1 from pg_constraint
                    where conrelid = 'mem.tasks'::regclass and conname = 'tasks_priority_check') then
        alter table mem.tasks add constraint tasks_priority_check check (priority in ('urgent', 'normal', 'low'));
    end if;
    if not exists (select 1 from pg_constraint
                    where conrelid = 'mem.tasks'::regclass and conname = 'tasks_transport_check') then
        alter table mem.tasks add constraint tasks_transport_check check (transport in ('db', 'rc', 'rc_in'));
    end if;
end
$do$;
update mem.tasks set priority = 'urgent' where urgent and priority = 'normal';
create unique index if not exists tasks_ext_ref on mem.tasks (ext_ref) where ext_ref is not null;
-- 배달원은 LISTEN memdb_tasks — 일이 들어오거나(insert) 상태 · 질문이 바뀌면 한 줄(json: id · to · from · status · op)
create or replace function mem.tasks_notify() returns trigger
language plpgsql as
$fn$
begin
    perform pg_notify('memdb_tasks', json_build_object('id', new.id, 'to', new.to_path::text,
                                                       'from', new.from_path::text, 'status', new.status,
                                                       'op', tg_op)::text);
    return null;
end
$fn$;
create or replace trigger tasks_notify after insert or update of status, question on mem.tasks
    for each row execute function mem.tasks_notify();

-- 깨우지 않는 참고 알림 (다음 사람 입력 때 훅이 붙인다)
create table if not exists mem.inbox (
    id                bigserial primary key,
    to_path           ltree not null,
    from_path         ltree,
    body              text,
    note_id           bigint references mem.notes(id) on delete set null,
    created_at        timestamptz not null default now(),
    delivered_at      timestamptz,
    delivered_session text
);

create index if not exists inbox_pending on mem.inbox (to_path) where delivered_at is null;

-- 마지막 백업 · 마지막 추출 · 마지막 오류 시각
create table if not exists mem.meta (
    key        text primary key,
    value      text,
    updated_at timestamptz not null default now()
);

-- 훅이 실제로 언제 도는지
create table if not exists mem.hook_events (
    id         bigserial primary key,
    at         timestamptz not null default now(),
    event      text,
    matcher    text,          -- trigger / source
    session_id text,
    cwd        text,
    ok         boolean,
    ms         integer,
    note       text
);

create index if not exists hook_events_at on mem.hook_events (at);

-- ================================================================ 10절: 검색 토큰 최소화

-- 10절 5: 같은 말 표. term(소문자) → canon. query_terms 가 낱말을 canon 으로 묶고, search 는 같은 묶음의 낱말 중
-- 하나라도 맞으면 그 낱말이 맞은 것으로 본다. 씨앗은 아래(멱등 — 있으면 그대로), 더하기는 `memdb synonym add`
create table if not exists mem.synonyms (
    term  text primary key check (term = lower(term) and term <> ''),
    canon text not null check (canon = lower(canon) and canon <> '')
);
create index if not exists synonyms_canon on mem.synonyms (canon);

insert into mem.synonyms(term, canon)
select v.t, v.c from (values
    ('도커', 'docker'), ('docker', 'docker'),
    ('레디스', 'redis'), ('redis', 'redis'),
    ('엔진엑스', 'nginx'), ('nginx', 'nginx'),
    ('포스트그레스', 'postgresql'), ('postgres', 'postgresql'), ('postgresql', 'postgresql'), ('pg', 'postgresql'),
    ('디비', 'db'), ('db', 'db'),
    ('게이트웨이', 'gateway'), ('gateway', 'gateway'), ('gw', 'gateway'),
    ('인증서', 'cert'), ('cert', 'cert'), ('certificate', 'cert'),
    ('쿠버네티스', 'kubernetes'), ('k8s', 'kubernetes'), ('kubernetes', 'kubernetes'),
    ('깃', 'git'), ('git', 'git'),
    ('패치', 'patch'), ('patch', 'patch'),
    ('배포', 'deploy'), ('deploy', 'deploy'), ('release', 'deploy'),
    ('롤백', 'rollback'), ('rollback', 'rollback'),
    ('방화벽', 'firewall'), ('firewall', 'firewall'),
    ('로드밸런서', 'loadbalancer'), ('lb', 'loadbalancer'), ('loadbalancer', 'loadbalancer')
) as v(t, c)
on conflict (term) do nothing;

-- 정규식 특수 글자를 글자 그대로로
create or replace function mem.re_escape(p text) returns text
language sql immutable strict as
$fn$ select regexp_replace(p, '([.^$*+?()\[\]{}|\\-])', '\\\1', 'g') $fn$;

-- 10절 1: 낱말 나누기(훅 · 명령이 같은 것을 쓴다).
-- 공백 · 구두점으로 자르고(안쪽 - _ . 은 낱말에 둔다), 소문자로, 끝의 조사 · 어미를 떼고(두 번까지),
-- 불용어 · 한 글자 낱말은 버린다(같은 말 표에 있는 낱말은 한 글자여도 둔다). #숫자 는 일감 번호(issue 칸에 '#숫자').
-- 같은 말 표로 canon 을 정하고, canon 이 같은 낱말은 하나로 묶는다(alts = 그 묶음의 모든 낱말).
create or replace function mem.query_terms(p_text text)
returns table(ord int, term text, canon text, alts text[], issue text)
language plpgsql stable as
$fn$
#variable_conflict use_column
declare
    v_tok   text;
    v_w     text;
    v_c     text;
    v_s     text;
    v_n     int := 0;
    v_pass  int;
    v_hit   boolean;
    v_keep  boolean;
    v_seen  text[] := '{}';
    -- 불용어(조사를 떼기 전 · 뒤 모두 본다)
    c_stop  constant text[] := array[
        '지난번', '저번', '예전', '이전에', '이전엔', '이전에는', '그때', '왜', '언제', '어떻게', '어떻게든', '어떤',
        '뭐', '뭔가', '뭐였지',
        '뭐였더라', '무엇', '무슨', '어디', '어디서', '어느', '누가', '누구', '그거', '그것', '이거', '이것', '저거',
        '저것', '거기', '여기', '있잖아', '있었지', '있었나', '있었던', '했지', '했나', '했던', '했었지', '됐지', '됐나',
        '됐던', '됐었지', '혹시', '좀', '다시', '이번', '그래서', '그런데', '근데', '그리고', '그럼', '그냥', '아까',
        '방금', '알려줘', '알려', '말해줘', '해줘', '봐줘', '찾아줘', '확인해줘', '설명해줘', '맞나', '맞지', '건가',
        '거야', '거지', '인지', '이야', '하는', '하던', '했어', '했다', '됐어', '됐다', '이런', '그런', '저런', '그렇게',
        '이렇게', '저렇게', '어째서', '왜냐', '관련',
        '대해', '대한', '있어', '없어', '있나', '없나',
        'why', 'how', 'what', 'when', 'the', 'and'];
    -- 어미(떼고 남은 것이 0글자 이상이면 뗀다 — 남은 한 글자는 뒤에서 버린다). 긴 것부터.
    -- 단, '인가' · '인지' 는 명사(인가 = 허가, 비인가 · 미인가, 인지)와 겹치므로 두 글자 이상 남을 때만 뗀다.
    -- 그래서 '인가' 하나만 있으면 낱말로 남고('이전' 도 이관 뜻이 있어 불용어가 아니다 — '이전에' 만 불용어),
    -- 어미 한 덩이로만 된 낱말(하는 · 이야 · 했다 …)은 불용어 목록으로 버린다.
    c_end   constant text[] := array[
        '했었지', '했었나', '했었던', '됐었지', '됐었나', '이었지', '이었나', '이었던', '했는지', '됐는지',
        '했지', '했던', '했나', '했어', '했다', '됐지', '됐나', '됐던', '됐어', '됐다', '었지', '았지', '였지',
        '었나', '았나', '였나', '었던', '았던', '였던', '었다', '았다', '였다', '인가', '인지', '이야', '하던',
        '하는', '관련'];
    -- 조사(떼고 남은 것이 두 글자 이상일 때만 뗀다). 긴 것부터
    c_josa  constant text[] := array[
        '으로는', '에서', '으로', '이랑', '하고', '에게', '한테', '부터', '까지', '처럼', '보다', '이나', '에는',
        '에도', '로는', '은', '는', '이', '가', '을', '를', '에', '의', '도', '만', '와', '과', '로', '랑', '나',
        '께', '거', '것', '때', '쪽'];
begin
    for v_tok in select m[1] from regexp_matches(coalesce(p_text, ''), '#[0-9]+|[[:alnum:]][[:alnum:]_.-]*', 'g') as m
    loop
        if v_tok ~ '^#[0-9]+$' then
            if v_tok = any(v_seen) then
                continue;
            end if;
            v_seen := v_seen || v_tok;
            v_n := v_n + 1;
            ord := v_n; term := v_tok; canon := v_tok; alts := array[v_tok]; issue := v_tok;
            return next;
            continue;
        end if;
        v_w := lower(regexp_replace(v_tok, '[._-]+$', ''));
        if v_w = '' or v_w = any(c_stop) then
            continue;
        end if;
        if not exists (select 1 from mem.synonyms s where s.term = v_w) then
            for v_pass in 1..2 loop
                v_hit := false;
                v_keep := false;
                foreach v_s in array c_end loop
                    if right(v_w, char_length(v_s)) = v_s then
                        if char_length(v_w) - char_length(v_s) >= (case when v_s in ('인가', '인지') then 2 else 0 end) then
                            v_w := left(v_w, char_length(v_w) - char_length(v_s));
                            v_hit := true;
                        else
                            v_keep := true;     -- 비인가 · 미인지 · 인가: 명사 끝 — 조사('가')도 떼지 않는다
                        end if;
                        exit;
                    end if;
                end loop;
                if not v_hit and not v_keep then
                    foreach v_s in array c_josa loop
                        if char_length(v_w) - char_length(v_s) >= 2 and right(v_w, char_length(v_s)) = v_s then
                            v_w := left(v_w, char_length(v_w) - char_length(v_s));
                            v_hit := true;
                            exit;
                        end if;
                    end loop;
                end if;
                exit when not v_hit or v_w = '' or exists (select 1 from mem.synonyms s where s.term = v_w);
            end loop;
            v_w := regexp_replace(v_w, '[._-]+$', '');
            if v_w = '' or v_w = any(c_stop) then
                continue;
            end if;
            if char_length(v_w) < 2 and not exists (select 1 from mem.synonyms s where s.term = v_w) then
                continue;
            end if;
        end if;
        v_c := coalesce((select s.canon from mem.synonyms s where s.term = v_w), v_w);
        if v_c = any(v_seen) then
            continue;
        end if;
        v_seen := v_seen || v_c;
        v_n := v_n + 1;
        ord := v_n; term := v_w; canon := v_c; issue := null;
        alts := array(select x from (select v_w as x union select v_c union
                                     select s.term from mem.synonyms s where s.canon = v_c) u order by (x <> v_w), x);
        return next;
    end loop;
end
$fn$;

-- 10절 1: 검색. 단계 1 = 모든 낱말(AND), 0건이면 2 = 하나라도(OR, 낱말 둘 이상일 때), 그래도 0건이면
-- 3 = 지난 기록(done · superseded · invalid) 포함 OR(+ p_kinds 가 null 이면 raw 도). 단계 1·2 는 p_kinds 가 null 이면
-- raw 를 뺀다. 낱말이 하나도 없으면(빈 질문) 조건만으로 최신순 목록(단계 1), 질문은 있는데 낱말이 다 걸러졌으면 0건.
--
-- 낱말 하나가 맞는다 = 제목 · 본문에 그 묶음(같은 말) 중 하나가 있거나(대소문자 무시, 같은 말로 넓힌 세 글자 이하
-- 영숫자는 낱말 경계에서만), 그 낱말이 p_path · 조상 사전의 토픽 이름 · 별칭이면 그 토픽을 가졌거나, #숫자 면 issue 칸
-- 또는 제목 · 본문에 그 번호.
-- 순위(score 내림차순): 일감 번호 일치(issue 칸 2 · 제목 1) ×1000 > 제목에 맞은 낱말 수 ×100 > 맞은 낱말 수(본문 ·
-- 토픽 포함) ×10 > 꼬리(similarity(제목, 낱말들) 0–1 + kind 가중치 0–0.5 + 최신 0–0.3) — 같으면 happened_on · id 최신.
-- kind 가중치: decision · todo · done 5 > fact 4 > context 3 > history 2 > summary 1 > raw 0 (×0.1).
--
-- p_scope: near(기본) = p_path 의 조상 + 자손, down = p_path 와 자손, all = 전부.
-- p_history: 단계 1·2 에서도 모든 status. p_stages: 이 단계만 차례로(예 '{3}') — 건수 세기용.
-- p_unconfirmed(12절 2, 0.7.0): 미확인 뜻 후보(status unconfirmed)도 넣는다 — 기본은 어느 단계에서도 뺀다
--       (`memdb find --all` 만 넣는다). 참이면 단계 1·2 의 status 조건에 unconfirmed 가 더해진다.
-- 반환: hits = 낱말 · 일감 번호로 맞은 수(토픽으로만 맞은 것은 빼고), topic_hits = 토픽으로 맞은 수,
--       total = 이 단계에서 맞은 전체 건수, kinds = 그 kind 별 건수(jsonb). 낱말은 앞 12개만 쓴다.
-- 0.7.0 에서 인자 p_unconfirmed 를 더했다 — 옛 꼴(인자 10개)은 지워 겹쳐 정의되지 않게 한다(멱등)
begin;   -- 지우기와 다시 만들기 사이에 훅이 함수 없음 오류를 보지 않게 한 트랜잭션으로
drop function if exists mem.search(ltree, text, text[], text[], date, int, date, boolean, text, int[]);
create or replace function mem.search(p_path ltree, p_query text, p_kinds text[] default null,
                                      p_topics text[] default null, p_since date default null,
                                      p_limit int default 5, p_until date default null,
                                      p_history boolean default false, p_scope text default 'near',
                                      p_stages int[] default null, p_unconfirmed boolean default false)
returns table(id bigint, happened_on date, kind text, status text, path ltree, topics text[], title text,
              issue text, stage int, score numeric, hits int, topic_hits int, total int, kinds jsonb)
language plpgsql stable as
$fn$
#variable_conflict use_column
declare
    t        record;
    v_n      int := 0;
    v_qs     text := '';
    v_re     text;
    v_tp     text;
    v_match  text[] := '{}';   -- 낱말마다 걸러내기 식(토픽 · 일감 포함)
    v_hit    text[] := '{}';   -- 낱말마다 글자 일치(0/1)
    v_th     text[] := '{}';   -- 낱말마다 제목 일치(0/1)
    v_tph    text[] := '{}';   -- 토픽으로만 맞음(0/1)
    v_iss    text[] := '{}';   -- 일감 번호 점수(0/1/2)
    v_any    text[] := '{}';   -- OR 걸러내기 조각
    v_res    text[] := '{}';
    v_base   text;
    v_where  text;
    v_lo     text;              -- 단계 1·2 의 kind · status 조건(단계 3 에서 이미 본 행을 빼는 데 쓴다)
    v_order  text;
    v_sql    text;
    v_st     int;
    v_cnt    bigint;
begin
    if coalesce(p_scope, 'near') not in ('near', 'down', 'all') then
        raise exception 'p_scope 는 near · down · all';
    end if;
    for t in select q.* from mem.query_terms(p_query) q order by q.ord limit 12 loop
        v_n := v_n + 1;
        v_qs := ltrim(v_qs || ' ' || t.term);
        if t.issue is not null then
            v_re := '(^|[^0-9])' || substr(t.issue, 2) || '([^0-9]|$)';
            -- 걸러내기(WHERE)는 NULL 이 거짓이라 coalesce 없이 둔다(body 의 trgm 색인을 쓸 수 있게).
            -- 점수 칸은 issue · body 가 NULL 이어도 0/1 이 되게 coalesce 한다(NULL 이면 합계 · 점수가 다 NULL 이 된다).
            v_match := v_match || format('(i.issue = %1$L or i.title ~ %2$L or i.body ~ %2$L)', t.issue, v_re);
            v_hit := v_hit || format('(coalesce(i.issue = %1$L, false) or i.title ~ %2$L '
                                     'or coalesce(i.body, '''') ~ %2$L)::int', t.issue, v_re);
            v_th := v_th || format('(i.title ~ %L)::int', v_re);
            v_iss := v_iss || format('(case when i.issue = %L then 2 when i.title ~ %L then 1 else 0 end)',
                                     t.issue, v_re);
            v_any := v_any || format('i.issue = %L', t.issue);
            v_res := v_res || v_re;
        else
            v_re := (select string_agg(case when a <> t.term and a ~ '^[a-z0-9]{1,3}$'
                                            then '(^|[^a-z0-9])' || mem.re_escape(a) || '([^a-z0-9]|$)'
                                            else mem.re_escape(a) end, '|')
                       from unnest(t.alts) a);
            v_tp := (select tp.name from mem.topics tp
                      where tp.path @> p_path
                        and (lower(tp.name) = any(t.alts)
                             or exists (select 1 from unnest(tp.aliases) al
                                         where regexp_replace(lower(al), '\s+', '', 'g') = any(t.alts)))
                      order by nlevel(tp.path) desc, tp.name limit 1);
            v_match := v_match || format('(i.title ~* %1$L or i.body ~* %1$L%2$s)', v_re,
                                         case when v_tp is null then ''
                                              else format(' or i.topics @> array[%L]::text[]', v_tp) end);
            v_hit := v_hit || format('(i.title ~* %1$L or coalesce(i.body, '''') ~* %1$L)::int', v_re);
            v_th := v_th || format('(i.title ~* %L)::int', v_re);
            if v_tp is not null then
                v_tph := v_tph || format('(i.topics @> array[%1$L]::text[] and not (i.title ~* %2$L or '
                                         'coalesce(i.body, '''') ~* %2$L))::int', v_tp, v_re);
                v_any := v_any || format('i.topics @> array[%L]::text[]', v_tp);
            end if;
            v_res := v_res || v_re;
        end if;
    end loop;
    if v_n = 0 and btrim(coalesce(p_query, '')) <> '' then
        return;                                 -- 질문은 있는데 낱말이 다 걸러짐 → 0건
    end if;

    v_base := case coalesce(p_scope, 'near')
                  when 'near' then format('(i.path @> %1$L::ltree or i.path <@ %1$L::ltree)', p_path)
                  when 'down' then format('i.path <@ %L::ltree', p_path)
                  else 'true' end;
    if p_topics is not null and cardinality(p_topics) > 0 then
        v_base := v_base || format(' and i.topics && %L::text[]', p_topics);
    end if;
    if not coalesce(p_unconfirmed, false) then
        v_base := v_base || ' and i.status <> ''unconfirmed''';
    end if;
    if p_since is not null then
        v_base := v_base || format(' and i.happened_on >= %L::date', p_since);
    end if;
    if p_until is not null then
        v_base := v_base || format(' and i.happened_on <= %L::date', p_until);
    end if;
    v_order := case when v_n = 0 then 'r.happened_on desc nulls last, r.id desc'
                    else 'r.sc desc nulls last, r.happened_on desc nulls last, r.id desc' end;

    for v_st in 1..3 loop
        if p_stages is not null then
            continue when not (v_st = any(p_stages));
        else
            exit when v_n = 0 and v_st > 1;
            continue when v_st = 2 and v_n < 2;
            continue when v_st = 3 and p_history and p_kinds is not null;
        end if;
        v_lo := case when p_kinds is not null then format(' and i.kind = any(%L::text[])', p_kinds)
                     else ' and i.kind <> ''raw''' end
                || case when not coalesce(p_history, false)
                        then ' and i.status in (''active'', ''open'''
                             || case when coalesce(p_unconfirmed, false) then ', ''unconfirmed''' else '' end
                             || ')' else '' end;
        v_where := v_base
                   || case when v_st < 3 then v_lo
                           when p_kinds is not null then format(' and i.kind = any(%L::text[])', p_kinds)
                           else '' end;
        -- 차례로 내려와 단계 3 에 왔으면 앞 단계(낱말 하나면 단계 1, 둘 이상이면 단계 2 = 같은 OR 조건)가 그 범위에서
        -- 0건이었다 — 그 범위(kind · status)는 다시 훑지 않는다(결과 · total · kinds 는 같고 본문 정규식 훑기가 준다).
        -- kind · status 는 not null 이라 not (...) 이 NULL 이 되지 않는다.
        if v_st = 3 and p_stages is null and v_n > 0 then
            v_where := v_where || ' and not (true' || v_lo || ')';
        end if;
        if v_n > 0 then
            if v_st = 1 then
                v_where := v_where || ' and ' || array_to_string(v_match, ' and ');
            else
                -- OR: 낱말 정규식을 하나로 묶어 한 번에 거른다(낱말마다 본문을 다시 읽지 않게)
                v_where := v_where || format(' and (i.title ~* %1$L or i.body ~* %1$L%2$s)',
                                             '(' || array_to_string(v_res, ')|(') || ')',
                                             case when cardinality(v_any) > 0
                                                  then ' or ' || array_to_string(v_any, ' or ') else '' end);
            end if;
        end if;
        v_sql := format($q$
            with c as materialized (
                select i.id, i.happened_on, i.kind, i.status, i.path, i.topics, i.title, i.issue, i.created_at,
                       %s as iss, %s as th, %s as hh, %s as tph,
                       %s as sim
                  from mem.items i
                 where %s),
            r as (
                select c.*, c.iss * 1000 + c.th * 100 + (c.hh + c.tph) * 10 + c.sim
                            + 0.1 * (case c.kind when 'decision' then 5 when 'todo' then 5 when 'done' then 5
                                                 when 'fact' then 4 when 'context' then 3 when 'history' then 2
                                                 when 'summary' then 1 else 0 end)
                            + 0.3 / (1 + greatest(current_date - coalesce(c.happened_on, c.created_at::date), 0) / 30.0)
                            as sc
                  from c)
            select r.id, r.happened_on, r.kind, r.status, r.path, r.topics, r.title, r.issue, %s,
                   round(r.sc::numeric, 3), r.hh, r.tph, (count(*) over ())::int,
                   (select jsonb_object_agg(k.kind, k.n) from (select c.kind, count(*) as n from c group by c.kind) k)
              from r
             order by %s
             limit %s $q$,
            coalesce(nullif(array_to_string(v_iss, ' + '), ''), '0'),
            coalesce(nullif(array_to_string(v_th, ' + '), ''), '0'),
            coalesce(nullif(array_to_string(v_hit, ' + '), ''), '0'),
            coalesce(nullif(array_to_string(v_tph, ' + '), ''), '0'),
            case when v_n = 0 then '0::real' else format('similarity(i.title, %L)', v_qs) end,
            v_where, v_st, v_order, greatest(coalesce(p_limit, 5), 0));
        return query execute v_sql;
        get diagnostics v_cnt = row_count;
        exit when v_cnt > 0;
    end loop;
end
$fn$;
commit;

-- 판 — CHANGELOG.md 의 맨 위 판과 같게 둔다(스키마를 다시 적용하면 갱신)
insert into mem.meta(key, value, updated_at) values ('schema_version', '0.8.2', now())
on conflict (key) do update set value = excluded.value, updated_at = now();
