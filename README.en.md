[한국어](README.md) | English

# memdb-kit

A bundle of hooks and commands that keeps Claude Code session memory in PostgreSQL. Version 0.8.2 ([changelog](docs/CHANGELOG.md), Korean)

> **Summary** — memdb-kit stores Claude Code session memory (current state, decisions, todos, done items, facts, raw prompts) in PostgreSQL instead of markdown notes. Six Claude Code hooks record transcripts and compaction summaries and inject a compact "current state" (≤4000 chars) at session start, after compaction, and when a prompt asks about past work. A small CLI (`memdb`) lets the model search (`ask`, `find`, `show`) and record (`wrap`, `add`) with one tool call. Secrets and `<private>…</private>` spans are masked before anything is stored. Sessions can hand work to each other through the DB (`memdb task put` — the body is written once, the receiver is woken with a one-line signal or by an optional dispatcher daemon, results come back as one line), including sessions on another machine via Remote Control. Requires PostgreSQL ≥ 14 with `ltree` and `pg_trgm`, python ≥ 3.8 and psycopg2. Install with `./install.sh --dsn "…"`, remove with `./uninstall.sh`. Docs are Korean-first (this README is the English version); Korean stemming is rule-based (no morphological analyzer). License: MIT (see `LICENSE`).

## What it is

When you carry a session over with markdown save files, the model has to read and grep several files every time it picks the work up (each tool call re-reads the whole context), and it is easy to forget to save or to spin in circles. memdb instead:

- **Saves through hooks** — at the end of a response, just before compaction, and at session end, it extracts the human's prompts, changed files and commands as raw text. At compaction it files the four blocks at the end of the summary (current state · decisions · todos · done items) as items
- **Injects what you need through hooks** — a "current state" bundle at session start and at the first prompt after compaction, and the 4 most relevant items when a prompt asks about past work
- **One-shot search** — `memdb ask "question"` returns the list and the body of the top hit in one call. It strips Korean particles and endings, groups synonyms (e.g. 도커 = docker), and widens itself to OR and to past records when there are 0 hits
- **Secrets are masked before storing** — API keys, tokens, password-like strings, PEM blocks and `<private>…</private>` spans are replaced with `[가림:종류]` (masked:kind) or `[private 생략]` (private omitted) before they reach the DB or logs (0.7.0)
- **Things survive even if you forget wrap** — from the human prompts of a session that ended without wrap, rule-based extraction sets aside meaning candidates (unconfirmed) and mentions them in one line in the state (`memdb pending` · `confirm` · `dismiss`)
- **Fewer tokens when sessions give each other work** — `memdb task put` writes the body to the DB once; the receiving session wakes on a one-line signal (or the dispatcher `memdb dispatch`) and a hook attaches the body. Instead of a reply, one `task done`; the sender gets a one-line "done" on its next prompt. Another machine gets a compressed text plus a one-line report (Remote Control) (0.8.x)

## How it works

```
Claude Code                         memdb hook (hooks/memdb_hook.py)                  PostgreSQL (schema mem)
───────────                         ────────────────────────────────                  ──────────────────────
session start ─ SessionStart ─────▶ if in scope, inject state bundle (≤4000 chars) ◀─ items · tasks
human prompt ─ UserPromptSubmit ──▶ first prompt after compaction: state; for       ─▶ mem.search(…)
                                    "last time · why · #task" prompts: 4 related
                                    items (≤600 chars), notices (inbox) — in one go
end of response ─ Stop (async) ───▶ new transcript lines → prompts · changed files · commands ─▶ items (kind raw)
before compaction ─ PreCompact ───▶ same extraction + prints "write the four blocks at the end of the summary"
after compaction ─ PostCompact ───▶ four blocks → context · decision · todo · done ──▶ items
session end ─ SessionEnd ─────────▶ same extraction (+ meaning candidates if no wrap) ─▶ items (unconfirmed)
model ─ Bash: memdb ask/find/show/wrap/add/task … ────────────────────────────────────▶ (same DB)
dispatcher (optional) ─ memdb dispatch (resident) ◀── LISTEN memdb_tasks ── task put · done
             └ wakes an idle room by inserting one line [memdb N tasks — task#…] (MEMDB_WAKE_CMD)
```

- Only sessions opened in folders covered by the scope file (`conf/memdb_roots`) are recorded and injected
- The hooks never block Claude Code on any error (always exit 0, within 2 seconds, errors go to one line in `log/hook-errors.log`)
- path: the workspace top (`~/Workspace`) → `ws`, folders below it → ltree such as `ws.proj.svc`. Search covers ancestors + descendants; state covers that path only

## Install

Requirements: PostgreSQL 14 or later (+ contrib: `ltree` · `pg_trgm`), `psql`, python 3.8 or later + psycopg2 (`pip install psycopg2-binary`), and a role that may create the DB (or an empty DB created beforehand).

```bash
git clone <this repository> ~/memdb-kit && cd ~/memdb-kit
./install.sh --dry-run --dsn "host=/var/run/postgresql dbname=claude_mem"   # only show what it would do
./install.sh --dsn "host=/var/run/postgresql dbname=claude_mem"            # install
```

What `install.sh` does (idempotent — safe to run repeatedly):

1. Preflight checks: python ≥ 3.8 · psycopg2 · psql · settings.json (is it valid JSON) · PostgreSQL ≥ 14 · extensions ltree · pg_trgm · (if the DB does not exist) permission to create it. If any check fails it changes nothing and stops
2. Files: with `--home DIR` the code is copied there (by default it is used right from this folder). Creates `conf/memdb.conf` (0600) and `conf/memdb_roots` (initially `<workspace>/**`) if they are missing
3. DB and schema: creates the DB if it is missing and applies `sql/schema.sql`
4. Adds 6 hooks (SessionStart · UserPromptSubmit · Stop (async) · PreCompact · PostCompact · SessionEnd) to `~/.claude/settings.json` — first backs it up as `settings.json.memdb-bak-<timestamp>`, leaves hooks already present as they are, and does not touch other hooks or other keys
5. **Only prints** the CLAUDE.md rule snippet (`claude-md/memdb-rules.md`). With `--write-claude-md` it appends the snippet once to the end of `~/.claude/CLAUDE.md` — if the snippet already there differs from this version (upgrade), it backs up and replaces only that snippet (`begin` … `end`) with the new one
6. `memdb health`

Options: `--dry-run` · `--home DIR` · `--dsn DSN` · `--workspace DIR` · `--settings FILE` · `--write-claude-md` · `--claude-md FILE` · `--python PY` · `--no-db`

Connecting to a DB on another PC (e.g. from a laptop over a VPN or private network to a development server's PostgreSQL): allow connections from that address on the server (`listen_addresses` · `pg_hba.conf`), then use `--dsn "host=devbox port=5432 dbname=claude_mem user=me"`. Do not put the password in the DSN; keep it in `~/.pgpass`. memdb does not change server settings.

## Configuration

`conf/memdb.conf` (example: [`conf/memdb.conf.example`](conf/memdb.conf.example)) or environment variables of the same name. Environment variables win.

| Key | Default | Meaning |
|---|---|---|
| `MEMDB_DSN` | `dbname=claude_mem` | libpq connection string (socket or TCP) |
| `MEMDB_WORKSPACE` · `MEMDB_WS_LABEL` | `~/Workspace` · `ws` | Workspace top and its path label |
| `MEMDB_ROOTS_FILE` | `conf/memdb_roots` | Scope file — one folder per line; a trailing `/**` means everything below it ([example](conf/memdb_roots.example)) |
| `MEMDB_INJECT` | `1` | `0` means record only, do not inject |
| `MEMDB_TOPICS_FILE` | `conf/topics.json` | Seed topic dictionary for `memdb topic seed` ([example](conf/topics.json.example)) |
| `MEMDB_PG_START` | (none) | Start-up script if you launch a local PostgreSQL yourself ([example](conf/pg-start.sh.example)) |
| `MEMDB_BACKUP_DIR` · `MEMDB_BACKUP_KEEP` · `MEMDB_LOG_DIR` | `backup/` · 14 · `log/` | Backups and hook error log |
| `MEMDB_PYTHON` | (written by install) | python used to run `bin/memdb` |
| `MEMDB_NOISE_PREFIXES` | (none) | Heads of prompts injected by other hooks (excluded from raw extraction and pre-injection) |
| `MEMDB_META_HUMAN` | (none) | `telegram` records Telegram channel prompts that arrive flagged isMeta (`<channel source="plugin:telegram…">`) as human input (wrapper tag stripped). Other isMeta prompts stay excluded |
| `MEMDB_TRANSPORT_FILE` | `conf/transport` | Maps the recipient path prefix of `task put` to `db` (same DB) or `rc` (another machine, compressed text) [+ SendMessage address] ([example](conf/transport.example)) |
| `MEMDB_WAKE_CMD` | (none) | Command template the dispatcher uses to insert one line into an idle room — `{path}` `{target}` `{text}` are filled in shell-quoted. If empty, it does not wake anyone and just queues |
| `MEMDB_WAKE_TARGETS` | `conf/wake_targets` | Where the dispatcher wakes — one `path wake-target` per line (wake-target = `{target}` of the command template) ([example](conf/wake_targets.example)) |
| `MEMDB_CC_SOCKS` | `/tmp/cc-socks` | Claude Code built-in SendMessage socket folder (the address `memdb who` shows is `uds:<here>/<pid>.sock`) |
| `MEMDB_HOME` · `MEMDB_CONF` | this folder · `conf/memdb.conf` | Where memdb lives · location of the config file |

## Commands

`bin/memdb <command>` (put it on PATH or `alias memdb=~/memdb-kit/bin/memdb`). Output is short; lists are one line each (≤160 chars).

| Command | What it does |
|---|---|
| `state [--path P]` | The current-state bundle (the text the hook injects) |
| `ask "question"` | Top 5 related list + body of the top hit (≤2000 chars) — for past work, try this first |
| `find word… [--kind K] [--topic T] [--since D] [--history] [--raw] [-n N]` · `show ID` | Search · show body |
| `wrap [--path P] [--topic T] < text` | Wrap up with a four-block text (current state · decisions · todos · done items) — same rules as the compaction hook. Old items whose titles resemble a new decision or todo are shown as "replacement candidates" (no automatic replacement) |
| `add --kind K --title T [--body B] [--issue I] [--topic T]` · `add --batch -` | Add an item (replacement candidates are shown too) |
| `done ID` · `supersede OLD NEW` · `invalid ID` | Change status (superseding a decision leaves a history line) |
| `pending [--path P]` · `confirm ID [--kind K]` · `dismiss ID…` | View unconfirmed meaning candidates (extracted by rules from sessions that ended without wrap) · promote to a proper item · discard |
| `hygiene [--path P] [--inbox]` | Hygiene report — similar decision/todo pairs, stale todos and unconfirmed items (SessionStart runs it weekly in the background into the inbox) |
| `redact-scan [--path P] [--apply]` | Scan text already stored for secrets (values are not shown). `--apply` masks in place after a backup |
| `topics` · `topic add/alias/seed` · `synonym add/list` | Topic (track) dictionary · synonym table |
| `note put/get` · `inbox put/take` | Long text · informational notices (do not wake — attached to the receiver's next prompt) |
| `task put --to a[,b…] --title T [--priority urgent|normal|low] [--transport auto|db|rc] < body` · `task put --batch -` | Put work between sessions — the body is a single note, one line per recipient (a SendMessage signal "task#N" only when waking; compressed text for another machine). `--from-message` brings a received compressed text or one-line report into this DB |
| `task take/done/fail/ask/show/list` · `task send/set` (legacy form) | Take work · finish (one-line result) · fail · ask · show · list |
| `who [path]` | Sessions at that path · idle/working · last activity · SendMessage address |
| `dispatch [--once] [--scope P] [--wake-cmd template] [--targets file] [--dry-run]` | Dispatcher (resident) — wakes idle rooms and bundles completions to the hub ([install](docs/INSTALL-devbox.md), Korean) |
| `roots` | Contents of the scope file, with the path covered and the session count per line |
| `import DIR…` · `export [--path P]` | Import old markdown save files (`claude-sessions/`) · DB → markdown |
| `retitle` · `dedupe-todos` · `backfill-topics` | Cleanup (all support `--dry-run`, idempotent) |
| `backup` · `health` | `pg_dump` backup (keeps 14) · health check (includes dispatcher heartbeat and undelivered tasks) |

For design and rules in detail see [docs/DESIGN.md](docs/DESIGN.md) (Korean); for the tables see [docs/SCHEMA.md](docs/SCHEMA.md) (Korean).

## CLAUDE.md rules

The hooks alone give you saving and injection, but it only pays off if the model knows to "look in the DB first for past work, and wrap whenever something changes". Append [`claude-md/memdb-rules.md`](claude-md/memdb-rules.md) to the end of `~/.claude/CLAUDE.md` (`install.sh --write-claude-md`). **When you upgrade too**, run `install.sh --write-claude-md` again — if an old snippet remains, the model will not know the new version's rules (`<private>` · pending · task put, etc.). If the snippet differs it backs up and replaces only that part; if it is identical it leaves it alone (if you pasted it by hand, delete the old snippet and paste the new one). In short:

- Pick up work from the `[memdb 상태 — …]` (memdb state) block the hook injects. Do not read separate save files
- Past work: `[memdb 관련]` (memdb related) → one `memdb ask` → `find` · `show`. Cite evidence `#id` in the answer
- Recording: one `memdb wrap` at the end of any turn where a decision, todo or finished item arose; safe facts via `add --kind fact`. Wrap text that must not be kept in `<private>…</private>`
- Between sessions: notices via `inbox put`, work via `task put` + a one-line signal, no confirmation reply · the result is a single `task done`

## Tests

```bash
export MEMDB_TEST_ADMIN_DSN="host=/var/run/postgresql dbname=postgres"   # a role with CREATEDB
python3 tests/test_memdb.py      # functional tests (temporary DB claude_mem_kittest_* · temporary workspace, removed afterwards)
python3 tests/test_tasks.py      # work between sessions (0.8.0 — task put/take/done · who · hook one-liner)
python3 tests/test_rc_dispatch.py  # rc to another machine · transport · dispatcher (0.8.1 — waking uses a fake command that writes to a file)
python3 tests/test_install.py    # install → simulated run of the 6 hooks → uninstall (temporary HOME · temporary DB)
python3 tests/test_tcp.py        # CLI · hooks over a TCP DSN (uses a 127.0.0.1 relay if MEMDB_TEST_TCP_ADMIN_DSN is unset)
python3 tests/test_scrub.py      # pre-release check (no DB needed)
```

They do not touch the real `~/.claude` or the real DB. The large-transcript test in `test_memdb.py` creates a 400MB file (reduce it with `MEMDB_SKIP_MB=20`).

## Limitations

- **PostgreSQL is required** (14 or later, contrib extensions ltree · pg_trgm). There is no SQLite version
- **No Korean morphological analyzer** — stripping particles and endings is rule-based (a list). On rare occasions the end of a noun is wrongly cut as a particle (adding it to the synonym table prevents that); English is treated as whole words
- Korean word regexes cannot use the trigram index, so search scans the path scope sequentially. With around 10,000 items one search takes 50–250ms
- Compaction blocks are only filed if the model writes the four blocks at the end of the summary. If the headings are not recognized, that summary remains only as a summary and one line goes to the error log
- Scope decisions and path are based on the folder the session was opened in. If you `cd` during a session, the path does not change
- Within the hook time limit (2 seconds), a large transcript is extracted in several passes
- Sessions opened outside the workspace get an `ext.…` path
- Secret masking is pattern-based (regex) — it widely masks known prefixes (`sk-` · `ghp_` · `AKIA` …) and values after keys such as `password=` · `Authorization:` (it errs on the side of over-masking rather than missing). Wrap secrets that have no recognizable pattern in `<private>`. Use `memdb redact-scan` to inspect text already stored
- The dispatcher (`memdb dispatch`) needs a resident process and a way to put input into a room (`MEMDB_WAKE_CMD` — tmux, etc.). Without them the receiver gets the work at its next prompt or when a session opens

## Uninstall

If you made the dispatcher resident, stop it first (systemd `systemctl --user stop memdb-dispatch` · close the tmux window) — with it left running, `--drop-db` cannot drop the DB because connections remain.

```bash
./uninstall.sh                       # removes only this memdb's hooks from settings.json (after a backup). If the content equals the pre-install state, that backup is restored as is
./uninstall.sh --drop-db --yes       # also drops the DB (irreversible — first run memdb backup or memdb export)
```

The files (`MEMDB_HOME`) and the rule snippet appended to CLAUDE.md (`<!-- memdb-kit:begin -->` … `<!-- memdb-kit:end -->`) are not deleted — remove them by hand. To keep the DB contents as markdown: `memdb export --path <path> > saved.md`.

## License

MIT — [LICENSE](LICENSE). For how to contribute, see [CONTRIBUTING.md](CONTRIBUTING.md).
