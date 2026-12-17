# 기여하기 (Contributing)

> **English summary** — Contributions are welcome as a GitHub pull request, or as a `git format-patch` patch attached to an issue. Run the tests in `tests/` before sending (`tests/test_scrub.py` must report 0 hits on every PR; the others need PostgreSQL with `ltree` and `pg_trgm` plus psycopg2). Never include secrets, company names, customer data, internal paths or ticket numbers. Docs are Korean-first; short English notes are fine. Contributions are accepted under the MIT License — sign off each commit (`git commit -s`, Developer Certificate of Origin).

## 보내는 법

1. **GitHub PR** — 저장소를 fork 해 브랜치를 만들고 PR 을 연다. 한 PR 에 한 가지 일만 담고, 무엇을 왜 바꿨는지 짧게 적는다.
2. **패치 파일** — GitHub 계정이 없거나 PR 이 어려우면 `git format-patch -1`(여러 커밋이면 `-N`)로 만든 `.patch` 파일을 이슈에 첨부한다.
3. 큰 바꿈(스키마 · 훅 동작 · 설치가 만지는 설정)은 먼저 이슈로 의견을 묻는다.

## 시험

```bash
python3 tests/test_scrub.py -v   # DB 필요 없음. PR 마다 0건이어야 한다
# 아래는 PostgreSQL(ltree · pg_trgm) + psycopg2 + CREATEDB 권한 역할이 필요하다
export MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres"
python3 tests/test_memdb.py
python3 tests/test_tasks.py
python3 tests/test_rc_dispatch.py
python3 tests/test_install.py
python3 tests/test_tcp.py
python3 tests/test_review_repro_kit_1217.py
```

- 시험은 임시 DB · 임시 HOME 을 쓰고 실제 `~/.claude` 와 실제 DB 는 건드리지 않는다. 자세한 것은 README 「시험」.
- DB 를 쓸 수 없는 환경이면 `test_scrub.py` 만 돌리고, PR 에 나머지를 못 돌렸다고 적는다.
- 동작을 바꾸면 그것을 확인하는 시험을 함께 더한다.

## 넣으면 안 되는 것

- 비밀값(비밀번호 · 토큰 · 키 · 쿠키), 그것을 닮은 실제 값. 시험용 값은 누가 봐도 가짜로 만든다.
- 회사 · 고객 · 제품 이름, 사람 이름, 사내 경로 · 도메인 · IP · 메일, 내부 일감 번호.
- `tests/test_scrub.py` 가 걸러내는 낱말은 해시로만 둔다. 새로 막을 낱말은 `--hash` 로 해시를 만들어 더한다(낱말 자체를 파일에 쓰지 않는다).

## 문서

한국어를 먼저 쓰고, README 처럼 맨 위에 짧은 영어 요약을 두면 좋다.

## 라이선스 · 서명

이 저장소는 MIT 라이선스다([LICENSE](LICENSE)). 보낸 기여도 같은 MIT 로 받는다.

커밋마다 `git commit -s` 로 서명 줄(`Signed-off-by: 이름 <메일>`)을 단다 — [Developer Certificate of Origin](https://developercertificate.org/) 에 동의한다는 뜻이다. 패치 파일도 서명 줄이 있는 커밋으로 만든다.

## English

# Contributing

Contributions are welcome. Docs are Korean-first; short English notes are fine.

### How to send

1. **GitHub PR** — fork the repository, create a branch and open a PR. Keep one change per PR and briefly say what you changed and why.
2. **Patch file** — if you have no GitHub account or a PR is hard for you, attach a `.patch` file made with `git format-patch -1` (`-N` for several commits) to an issue.
3. For big changes (schema, hook behavior, settings the installer touches), ask for opinions in an issue first.

### Tests

```bash
python3 tests/test_scrub.py -v   # no DB needed. Must report 0 hits on every PR
# The following need PostgreSQL (ltree, pg_trgm) + psycopg2 + a role with CREATEDB
export MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres"
python3 tests/test_memdb.py
python3 tests/test_tasks.py
python3 tests/test_rc_dispatch.py
python3 tests/test_install.py
python3 tests/test_tcp.py
python3 tests/test_review_repro_kit_1217.py
```

- The tests use a temporary DB and a temporary HOME and never touch the real `~/.claude` or a real DB. See "Tests" in the README for details.
- If you cannot use a DB, run only `test_scrub.py` and say in the PR that you could not run the rest.
- When you change behavior, add a test that checks it.

### What must not go in

- Secrets (passwords, tokens, keys, cookies) or real values that resemble them. Make test values obviously fake.
- Company, customer or product names, personal names, internal paths, domains, IPs, mail addresses, internal ticket numbers.
- Words that `tests/test_scrub.py` filters out are kept only as hashes. To block a new word, create its hash with `--hash` and add it (never write the word itself in a file).

### Documentation

Write Korean first; a short English summary at the top, as in the README, is welcome.

### License and sign-off

This repository is MIT-licensed ([LICENSE](LICENSE)). Contributions are accepted under the same MIT license.

Sign each commit with `git commit -s` (a `Signed-off-by: Name <email>` line) — this means you agree to the [Developer Certificate of Origin](https://developercertificate.org/). Build patch files from commits that carry the sign-off line too.
