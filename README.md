Built and run by APEX.

# apex-control

Requests come in through Telegram.

The main APEX application. Contains the FastAPI backend, Next.js dashboard, background workers, APScheduler, Telegram bot, model router, doc engine, machine control, UPS safety, and integration ingestors.

**See [apex-core](https://github.com/Lazerhal/apex-core) for shared schemas and tooling.**

## Services
- `src/api/` — FastAPI REST API
- `src/worker/` — Background job workers
- `src/scheduler/` — APScheduler with SQLAlchemyJobStore
- `src/telegram_bot/` — Telegram control interface
- `src/model_router/` — AI model routing and cost tracking
- `src/doc_engine/` — Markdown parser, validator, sync engine
- `src/machine_control/` — Build node mode switching
- `src/power_safety/` — UPS monitoring and safe shutdown
- `src/ingestors/` — External service data collectors
- `src/dashboard/` — Next.js frontend (panelised)
- `src/forge_worker/` — Forge worker: builds queued change requests with headless Claude Code
- `src/scout/` — Scout: web research with sources, and scans of where the live projects' audience is and what their competitors do
- `src/scribe/` — Scribe: each project's documents as markdown, checked and scored
- `src/vision.py` — Pictures sent to Austin: what a screenshot shows, what a receipt says
- `src/images.py` — Image generation: images for the projects' sites and posts, made on this PC's GPU
- `src/semantic/` — Semantic search: what APEX holds about every project, found by meaning
- `src/gpu_backlog/` — Nightly GPU backlog: the search index, and which kinds of work this PC's models can do
- `src/site_look.py` — Oracle's daily look at the live pages, with pictures by `src/browser.py`
- `src/forge_look.py` — Says on a Forge PR what looks broken on the pages it changes
- `src/workflow.py` — The Workflow page: every job from idea to live, and whose turn it is
- `src/supervisor.py` — Supervisor: checks that everything runs, alerts through Austin
- `src/machine/` — Machine readings: GPU, VRAM, CPU, memory, disks, temperatures and fans, with history and alerts
- `src/github_ingest.py` — Sentinel's GitHub ingestor: commits, open PRs and CI for the Integrations page
- `src/findings_ingest/` — Sentinel's findings ingestor: Sentry errors, Plausible traffic and PostHog's app funnel into findings
- `src/daily_findings.py` — Oracle's daily findings: a look each morning across everything APEX stores
- `src/nexus.py` — Nexus's map: every module and project, its state, and the traffic between them, for the Map page
- `src/ventures/` — Ventures: the business roles, and the drafts they prepare for your OK
- `src/connector/` — The Claude connector: Claude sessions read APEX and, on this PC, propose changes
- `src/ledger/` — Ledger: income from Stripe and Gumroad (read only), and the register of every
  project's costs, dependencies and status

## Scout

`POST /api/scout/research` with `{"question", "project"?, "sensitive"?, "live"?}` searches SearXNG
(`infra/searxng` on `127.0.0.1:8890`, see its README), reads the top 5 pages (text only, at most
2 MB each, public addresses only), and has a model answer with numbered sources. It returns
`{id, answer, sources, provider_used, offline, fallback_reason}`, stores the report in `scout_reports`, and records
`scout.research.completed` or `scout.research.failed` events (module `scout`, without the
question). Same auth as the other endpoints.

Models, both through the model router (below): `nvidia` (Nemotron, hosted by NVIDIA) and `local`
(`qwen3:14b` on this PC).

- `sensitive: true` is fully offline: no search and no page fetches. The local model answers
  from what it knows, with no sources, and the reply says so (`offline: true`).
- Projects VLF and BAT still search the web, but only `local` summarizes: never `nvidia`.
- Anything else tries `nvidia` first and falls back to `local` on an error or rate limit.
- `live: true` asks Grok first (the Grok tier, below), then falls back to the above.

Scout needs `LITELLM_APEX_KEY` in APEX's `.env`. `SCOUT_SEARXNG_URL` is optional.

Page text is untrusted data. The model gets no tools, and its answer is only stored and shown.

In Telegram, Austin takes `/scout <question>`, `/scout private <question>` (offline, marked
"Offline answer, no sources") and `/scout live <question>` (the Grok tier; "private" among the first
words wins, in either order) and replies with the answer and up to 5 source links, split into
several messages when long.

The dashboard's Scout page lists the stored reports (`GET /api/scout/reports?project=&limit=`,
newest first, answers cut to a preview; `GET /api/scout/reports/{id}` for one whole, its sources
numbered as the answer cites them and only http(s) ones linked) and asks new questions through the
same `POST /api/scout/research`. A private question is hidden on the page until shown. Research can
outlast the tunnel's wait; the page then says so and checks the list every 15 seconds for the
stored report.

### Scout's Grok tier (live web and X)

    /scout live what are people on X saying about the Tormach 1100MX?   # in Telegram
    .venv/bin/python -m src.scout.grok "what is new in Grok 5?"         # one question, to check it

A live question goes to Grok Build, which answers with its own live web search and X search, with
numbered sources (`provider_used: "grok"`); a cited link to this PC or a local network is dropped.
Plain language works too: "search X for ...", "ask Grok about ...", "research live on ...", "what
are people on X saying about ..." ("privately" or "offline" before or after keeps it offline; "search
for live music" is ordinary research). On the Scout page, tick Live. It runs on the Grok login and sandbox of the Grok review (below) and is logged in model_runs
as `scout.grok`.

What goes to Grok, and what never does (the master plan: no private code or business data to
outside models):

- Only the question, in Scout's own fixed prompt: no pages, files, project data or memory. Anything
  shaped like a key or token in it becomes `[redacted]` (`src/grok_guard.py`), and every @ becomes
  ＠, since Grok would attach the file an @path names (Grok is told that ＠ is an X handle's @).
- Never a private question: `/scout private`, `sensitive: true` and "privately ..." are answered
  offline by the local model even when also asked live. `may_ask_grok()` in `src/scout/pipeline.py`
  is the only way to Grok, and the tier itself refuses a private question as well.
- Never a question of VLF or BAT (the local-only projects): they get the usual research, summarized
  on this PC, and the report says why.
- Grok keeps only its search tools (`SEARCH_TOOLS` in `src/scout/grok.py`). Every tool that reads
  files, runs commands or fetches a page from this PC (`web_fetch` above all, which could reach the
  dashboard or LiteLLM on this network) is taken away by name. If Grok starts with any other tool,
  any MCP server, or calls a tool it didn't report, it is stopped.

`SCOUT_GROK=false` turns the tier off; `SCOUT_GROK_PER_DAY` (default 20; 0 turns it off too) caps
live questions a day, counted from model_runs since midnight in `APEX_TIMEZONE`, apart from the
reviews' limit. `SCOUT_GROK_TIMEOUT` (default 240, 60 to 600) is how many seconds Grok may take
for one question in all; X questions run many searches. One try gets `SCOUT_GROK_TRY_TIMEOUT`
(default 90, 60 to 600): a slow try is stopped and the question asked again, while at least 60
seconds are left, since the same question often answers in under a minute the second time. Each
try counts toward `SCOUT_GROK_PER_DAY`. A citation number past the sources kept is taken out of
the answer, so none points to nothing. Off, past the cap, or when Grok fails (not
installed, signed out, past that time, a tool it may not have), the question gets the usual web research and the reply starts
"Grok was not used (why)". Restart the API and the bot (`apex-api` and `apex-bot`) after a
change in `.env`: the bot waits for Grok's time too.

First run on the PC: `.venv/bin/python -m src.scout.grok "a public question"` from the live
folder, as the user the API runs as. It prints the answer, the sources and the tools Grok used.
If it says Grok started with or called a tool it may not have, that is a tool name this version of
Grok uses: the name is in the message, and it goes in `SEARCH_TOOLS` only if it is a search on
xAI's side.

### Growth and competitor scans

    /scout growth DCL          # in Telegram: where the project's audience is
    /scout competitors DCL     # what its competitors offer, ask, and changed since the last scan
    .venv/bin/python -m src.scout.scans --about        # what would be said about each project; asks nobody
    .venv/bin/python -m src.scout.scans growth DCL     # one scan now, saves nothing

Two scans of a live project (`src/scout/scans.py`), built on the research above: the same search, the same page
reader and the same models. They only read public pages. Scout signs up, lists, posts and writes nowhere.

- **Growth:** directories, communities and newsletters the project's audience uses. Each with what a page says
  of it, why it may fit (the model's reading, and marked so) and what the place itself says about promotion.
- **Competitors:** up to six, with what they say they are, offer and ask. The next scan reads the same pages
  again, and code compares them: other prices, a sentence that is gone, a competitor that wasn't named before.
  A page that can't be read keeps what it said, with its old date, for two scans.

**Every claim is a quote.** The model only points at a sentence; code keeps it if it stands word for word on the
page, and stores the page and the day it was read. On other people's pages it has to stand near the name it is
about. On a competitor's own pages its name needn't be near; there a sentence that names another competitor is left
out, but one of its maker's other products can't be told apart by code, so read the quote. What can't be found again is
dropped. Words that forbid promotion win over the model's reading, wherever they stand on the pages read, and a page is
a competitor's own only if its address has the whole name and it speaks of the same kind of product. Two companies
with one name in one trade can't be told apart: look at the address. A scan that found little says so (`result: thin` or `nothing`, and `notes` in words) and fills nothing in.

**What leaves this PC** is the project's name and the sentences of its short description
(`docs/project-overview.md`) that are surely fit to be public: in the searches, and to Nemotron. When in doubt, a
sentence stays: one with a number (in words too), money, a plan, how it is built or who is behind it, a link, a list,
what stands under a heading of its own, and a sentence that leans on one that stayed. A line break ends no sentence.
If nothing is left, the project isn't scanned, and the page says why. `--about` shows what goes out and what stays,
for each project, and each scan keeps what it said and searched for. The goal, the
status note, costs, figures and code are never read for it. A local-only project (VLF, BAT) is scanned only when
asked: its name isn't searched for, and only the model on this PC reads. A project that isn't live can't be
scanned: what it is isn't public yet. Grok isn't used.

**Few requests.** At most 10 searches, and 30 pages one after the other, with each site's `robots.txt` asked first
(`src/scout/robots.py`, RFC 9309, its `Crawl-delay` too, and at least 2 seconds between two reads of a site). A
site that refuses its `robots.txt`, or asks for more than 30 seconds between reads, is left alone; then what the
search engine shows of the page is used, and the claim says so.

**By itself** the `scout-scans` job looks at 4:40 and does at most one scan a day: each live project with a public
Live URL (products, content sites and SaaS), each kind again after `SCOUT_SCAN_DAYS` (30). A failed one is tried
again after 3 days. `SCOUT_SCANS=false` leaves only those that are asked for. `/pause` holds the job too.

**Findings.** A place whose words on promotion were found and don't forbid it, a changed price, and a competitor
that two sites name for the first time become findings (`Source: scout ...`, low, L1: suggestions). At most 2 new ones a
scan, while fewer than 4 of Scout's wait for an answer (2 a project). A rejected one stays away.

**Reading them** from another module: `GET /api/scout/scans` (the newest of each live project and kind, whole;
`?project=KEY&kind=growth`), `GET /api/scout/scans/history`, or `latest()` and `history()` in Python. The fields
are in `src/scout/scan_rules.py` (`Scan`). `POST /api/scout/scans` with `{"project", "kind"}` starts one and answers
202 at once; 409 while another is going. Each scan is kept as an event (`scout.scan`), so there is no table of its
own. The Scout page shows them all.

## Reuse registry and the Reuse page

`reusable_assets` is the shared component and reuse registry: code, components, prompts,
templates, workflows, configs and docs one project has and others can use. The Reuse page shows and
edits it (`GET`/`POST /api/reuse`, `PATCH`/`DELETE /api/reuse/{id}`; projects named by
key; module `oracle` events `reuse.asset.created`, `.updated`, `.deleted`). A path in the source
project's repo links to that file on GitHub. Press an entry's name for its places in each project,
its tags, and Edit and Delete. Above the registry the page shows Oracle's cross-project suggestions
(below). Under it is Scribe's [prompt archive](#prompt-archive): the texts
of prompts that worked, not entries of the registry.

The hourly `reuse-check` job (`src/reuse/`) does three things, with git and no model:

- **Seeds** the registry with the ten patterns most projects end up needing (`patterns.py`): sign-in,
  billing, analytics, Telegram handlers, markdown validators, prompts, deploy files, affiliate links,
  interface components and logging. Each comes in once. After that it is yours: an entry you change
  stays changed, and one you delete stays deleted.
- **Finds** which projects have each pattern, and where, by file names and common libraries. "Found
  in" on the page means that a project has its own version; "used by" is what you filled in.
- **Checks** that the path of every entry is still on its project's main branch. It sets "last
  checked" to today, or the page says "not in this PC's copy of the main branch" (`git fetch` in the
  checkout if it is on GitHub). Changing where an entry points clears its "last checked".

It reads each project's main branch in its checkout on this PC (`local_path`), as last fetched: not
the working folder, never an `.env`. A project without a checkout is named above the entries.
Only paths are kept, in the database (`projects.metadata`), so nothing of a private repo comes into
this one. To see it without waiting for the job:

    .venv/bin/python -m src.reuse          # every project, saves nothing
    .venv/bin/python -m src.reuse GGD      # one
    .venv/bin/python -m src.reuse --save   # what the job does, now

### Cross-project suggestions

Every morning at 6:40 the `reuse-suggestions` job (`src/reuse/suggest.py`) looks for something one
project has that would help another, and suggests it on the Reuse page. Plain rules decide
(`src/reuse/match.py`), on what APEX already stores:

| It suggests | When |
|---|---|
| A pattern the project doesn't have | The hourly check found none on its main branch, and open tasks, known issues, risks or findings of its own are about it |
| Another project's version | Its own has open problems (one high, or several), and the other's has none |
| Logging that keeps secrets out, or analytics | It has none, and it signs people in or takes payments, or is live at its own address |
| An entry you added yourself | What is open in the project is about it: two of its tags or its whole name in one title, so tags are worth filling in. The entry has to say which project it comes from, and where it is |
| How another project solved it | An open problem reads like something another project finished in the last year |

Each one says where the thing lives, what in the project it goes by, and about how much work it is: by
the size of the files in the checkout on this PC, one step more when the other project is in another
language. That is a rough guess. The local model (qwen3:14b on this PC) may put the reason in a sentence
above the plain facts. It is kept only when every name and number in it is in the facts, and no other
model is ever asked.

**Few, and yours to decide.** At most five wait for an answer at a time, two a project. **Dismiss** is
for good: that thing isn't suggested to that project again (Undo is there until you leave the page;
later, reopen it on the Findings page). So is marking it done. One you haven't decided on is taken back
by itself when its reason is gone, such as when the task is closed or you add the project to the entry's
"used by". Nothing is ever changed in a project. Projects that are paused, parked, retired or only an
idea get none, but what they have can still be offered to others.

**With semantic search** (below) an item also counts when it is close in meaning to an entry and to no
other, for half as much as one with the same words. While it is off or not set up, only words count.
What it said of an open suggestion then still holds, for as long as the item is open under the same
title. How close is close enough (`CLOSE`, `CLEARLY` and `FIX_CLOSE` in `match.py`) was not measured on
real items yet: the preview prints each score.

    .venv/bin/python -m src.reuse.suggest          # what it would suggest, and why; saves nothing
    .venv/bin/python -m src.reuse.suggest GGD      # only for this project
    .venv/bin/python -m src.reuse.suggest --save   # what the job does, now: for every project

## Semantic search

`src/semantic/` finds what APEX holds about every project by meaning: "checkout breaks on phones"
finds a finding called "Cart button does nothing on iOS". It covers projects, registry entries,
findings, ideas, tasks, notes, decisions, known issues, risks and Scout reports, without what went with a
deleted project (nor private Scout reports, handoffs or Scribe's files; `sources.py` says why). It is the ground
for Oracle's cross-project suggestions (above), and for finding de-duplication, which comes later.

- **The model** is `qwen3-embedding:0.6b` in Ollama, `embed` in LiteLLM. It turns a text into 1,024
  numbers, on this PC's GPU only, through the GPU broker: a search goes ahead of batch work, and the
  index is batch work. Each call is in `model_runs` (`semantic.search`, `semantic.index`), without its
  text.
- **The index** is the table `semantic_chunks`. The `semantic-index` job brings it up to date every
  hour and sends the model only what is new or changed. A `/gpu` hold stops it; the next run goes on.
  The table can always be made again, so nothing is lost with it.
- **The search** is done by pgvector in APEX's Postgres. It compares every vector, so it always finds
  the true closest ones; 5,000 pieces take about 50 ms.

`POST /api/search` with `{"query": "...", "kinds": ["finding"], "project": "GGD", "limit": 10}` (only
`query` is needed) gives the closest items with a score, 1 being the same meaning. The closest come
back even when none really fits. By hand:

    .venv/bin/python -m src.semantic check             # what is set up and what is missing
    .venv/bin/python -m src.semantic index             # what the hourly job does, now
    .venv/bin/python -m src.semantic search "checkout breaks on phones" --kind finding

`SEMANTIC_SEARCH=false` in `.env` turns it off.

### Setting it up (once)

Until step 3 the job is skipped and a search says what is missing. Nothing else in APEX needs any of
this, and the migration runs without it.

1. Get the model (about 640 MB): `ollama pull qwen3-embedding:0.6b`
2. After the deploy, let LiteLLM and APEX's key know it:

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose restart litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
   ```

   It says `apex: ready`, `hermes: ready` and `claude: not set up`.
3. Give APEX's Postgres pgvector. The database stays where it is; only the image changes, to the
   official one with pgvector for the same Postgres version. That image sorts text in another way than
   the `alpine` one, so **every index has to be rebuilt before APEX writes again** (step d), or rows
   can seem to be missing and doubles can slip in. APEX is down for a few minutes.

   a. Make a backup and stop everything that writes (the supervisor too, or it may start them again):

      ```sh
      sudo systemctl start apex-backup && sudo systemctl stop apex-supervisor.timer apex-supervisor.service && sudo systemctl stop apex-bot apex-forge-worker apex-api
      ```

   b. In Coolify, open APEX's Postgres. Its image is probably `postgres:16-alpine`: change it to
      `pgvector/pgvector:pg16`. With another number there, use that number (`postgres:17-alpine`:
      `pgvector/pgvector:pg17`), never a higher one: the data only opens in its own version.
   c. Save, restart the database there and wait until it is healthy.
   d. Rebuild the indexes, then check every one of them. The container is this PC's; for another
      one run `export APEX_DB_CONTAINER=<its name>` first. It must end with a count, not with an
      error:

      ```sh
      DB=${APEX_DB_CONTAINER:-lbkx3r75w3gyostpl87xq2yc}; docker exec "$DB" sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "REINDEX DATABASE" -c "CREATE EXTENSION IF NOT EXISTS amcheck" -c "SELECT count(bt_index_check(c.oid)) AS indexes_ok FROM pg_class c JOIN pg_am a ON a.oid = c.relam WHERE a.amname = '"'btree'"' AND c.relkind = '"'i'"' AND c.relpersistence = '"'p'"'" -c "DROP EXTENSION amcheck"'
      ```

   e. Start APEX again: `sudo systemctl start apex-api apex-bot apex-forge-worker apex-supervisor.timer`

   To go back, do the same with the old image, step d included, after
   `DROP EXTENSION IF EXISTS vector` in the database.
4. Make the index, then check: the model and pgvector say `ok`.

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.semantic index; .venv/bin/python -m src.semantic check
   ```

A backup made from then on needs this image to restore without an error about `vector`. On another
Postgres everything but the search is still restored.

## Reports page

`GET /api/reports?period=day|week` works out the last 24 hours or 7 days on request from what
APEX already stores, and writes nothing: tasks done and Forge changes merged; what is stuck
(blocked tasks, failed Forge requests, approvals waiting, open PRs untouched for 3 days, failing
CI on a default branch); the most urgent open tasks; model spend per project and Ledger income;
events per module; new ideas, findings, Scout reports and approvals; machine alerts. Each live
project gets a health of good, watch or attention with its reasons (CI failing, critical
findings, docs in conflict and a failed GitHub read need attention; critical or blocked tasks,
high findings, stale docs, a low spec score or no commit for 30 days on a live or active project,
and a cost flag are worth watching). "Last week" starts with Oracle's written review.

### Oracle's weekly review

Every Monday at 7:15 the `weekly-review` job (`src/weekly_review.py`) writes up the last seven days: a
headline, how the week went, and a plan for the next one. Austin sends it, the Reports page shows it
under "Last week" with the eleven before it, and `/weekly review` sends the newest one again. It reads
what is stored and each project's main branch, and changes nothing. `WEEKLY_REVIEW=false` in `.env`
turns it off (then restart `apex-api`). By hand, from the live folder:

    .venv/bin/python -m src.weekly_review          # writes one now and prints it, keeps nothing
    .venv/bin/python -m src.weekly_review --save   # what the job does, now: kept, and sent to Telegram
    .venv/bin/python -m src.weekly_review --show   # the newest one there is

Code works out the facts: tasks done, Forge requests and changes merged (in the overnight batch's
words where it summed one up, else under its own title), what is stuck, projects that need attention,
serious new findings, what is next up and income, and the counts beside the week before's. The `local`
model (qwen3:14b on this PC, so nothing leaves it and it costs nothing) then puts them into words. It has
to say which facts each sentence is from, and a sentence is only kept when

- every name and number in it is in those facts, and they are about the project it names;
- it gives no counts of its own;
- it says how things stand as its facts do (`src/weekly_claims.py`, by a list of words): of something
  still open that it is open, never that it is done, passes or is back, and of something finished never
  that it is broken. A plan has something open behind it.

An answer that fails is asked for once more, then the sentences that fail are left out. That stops made-up
names and numbers and the usual ways of getting a state wrong, not every wrong reading, so the page shows
under each sentence what it is from. When the model gives no answer (the GPU is held for more than 15 minutes, say) or nothing it wrote
passes, the review goes out in plain facts and says why. What could not be read is named in it, also a
checkout that is behind GitHub, since nothing is fetched. A review written late (the PC was
off on Monday, up to a day and a half), or after a Monday without one, starts where the last one ended and
says how many days it covers. That is 31 at most, and it names the days before those as missing.

Each review is an event (`review.written`, module `oracle`); `GET /api/weekly/reviews?limit=12` gives them.
To add facts, such as another module's, add a function to `SOURCES` in `src/weekly_review.py`: it gets a
database session and the week's report, and returns a `Section` or nothing (`fact(..., states=True)` for a
fact that says how things are, not what somebody wants done). One that fails costs the
review only its own section.

### Kill score

Which projects should be paused, simplified or retired. Each gets a score from 0 (keep going) to 100
(the strongest case for stopping), at the end of the Reports page and at `GET /api/kill-scores`. Press
Why for each part's points, its reason and the evidence behind it. Plain rules (`src/kill_rules.py`) on
what APEX already stores: no model, no calls, no settings.

| Part | Points | All of them when |
|---|---|---|
| Work | 35 | Nobody has worked on it for 90 days in development (counted from 14), 240 live (from 60), 180 paused (from 30), 120 before that (from 30). Work is a commit on the main branch, a task, a note, a decision, a Forge request, a handoff somebody wrote, a Claude Code session or its stage set on its page; never what a bot or APEX itself did, the Forge worker's runs included |
| Money | 25 | It costs $20 a month or more, and brings in nothing; less for a smaller loss, or when some of it comes in. Costs are Ledger's; income is Ledger's average over 90 days (a younger project's over its own days), or what the project's documents say when Ledger has never read any in US dollars |
| Use | 25 | Nobody visited it in 7 days; none from 50 visitors on (GA4, or Search Console's clicks when they are more) |
| Upkeep | 15 | 5 for each critical and 3 for each high finding or known issue that is open, 5 for a hosted part that is down (not for a paused project), 4 for checks that fail on the main branch |

Money and use count only for a project that is live, or paused with a live address. Infrastructure and
governed systems aren't there to earn or to be visited: a live one gets no points for either, so one that
simply runs isn't flagged for being left alone. The score is the points a project got of those it could
get.

**When there is too little data.** A part APEX can't judge is "not known", never 0: a repo not read
lately, a cost with no figure, income Ledger doesn't read, a site without GA4. So is work when the newest
thing is a bot's commit, or an open pull request that somebody, or a bot's comment, touched: once those are
old too, nobody has worked on it since. Upkeep is always judged, on the findings, issues and checks APEX
has, and names the hosts it couldn't read. With work not known, or
less than 60% of the weight judged, there is no score, only what is missing. A project in its first 30
days isn't judged either.

**What it suggests.** From 50 a project is flagged: to simplify, when it is still worked on or pays for
itself; to retire, when it is paused already, or from 75 with nobody working on it; else to pause. One
that was paused, or worked on while paused, in the last 30 days is left alone, whatever its score. The
`kill-scores` job (6:20 every morning) makes one finding of type `kill-score` for each flagged project
and keeps it up to date, so it also shows on the Findings page and in `/recommend`. It is L1: nothing is
parked, paused or closed by it. Reject the finding, or mark it done, and that answer stands for 90 days;
a project that is still flagged then gets a new one. When a project isn't flagged any more, or is parked
or retired, its open finding is marked quiet. Parked and retired projects get no score.

    .venv/bin/python -m src.kill_score          # every project, with the evidence; saves nothing
    .venv/bin/python -m src.kill_score GGD      # one
    .venv/bin/python -m src.kill_score --save   # what the job does, now

## Parked projects and hidden Forge requests

Both take things out of view without deleting anything. To take a project out of APEX altogether, see
Removing a project, below.

**A parked project** has the stage `parked`, set from the stage menu on its own page (or `PATCH
/api/projects/{id}`). Its tasks, findings, Forge requests, CI and pull requests stay out of the
Tasks, Findings and Reports pages, the open-task and finding counts, `/recommend`, `/weekly` and the
morning brief, and the overnight batch drafts nothing for it. The Projects page still lists it, marked
`parked`, and money totals still include what it costs. Move it to any other stage and everything is
back. To look without unparking: "Show parked projects" on the Tasks and Findings pages,
`include_parked=true` on `GET /api/tasks`, `/api/findings` and `/api/friction`, or name it (`/recommend BAT`, `/task
BAT`). Parking doesn't stop work: a request queued for it is still built, and its repo and services
are still read (the Integrations and Forge pages show them). Its approvals always show, in the brief
and on the Reports page too: the ones waiting for your answer, and what APEX did on its own (L4) with
how to undo it. `parked` is APEX's own stage, not in the schema's list; its documents need what a
project in planning does.

**A hidden Forge request** is one that is over (merged, rejected, failed or cancelled) and was hidden
with Hide on the Forge page or `/forge hide KEY-n`. It leaves the lists, the counts, the Reports page
and `/weekly`; the request, its events and the logs stay. "Show hidden" on the Forge page lists hidden
ones, dimmed and still not counted, each with Unhide (`/forge unhide KEY-n`). One that is queued again
shows again by itself. `POST /api/change-requests/{ref}/hide` and `/unhide`;
`GET /api/change-requests?include_hidden=true` lists them too.

## Removing a project

For a project that shouldn't be in APEX at all, such as one that was only a test. `/project KEY remove`, or
Remove from APEX at the end of the project's own page, shows what it would do and files a request
(`oracle.park_project.remove`, L3): `/approve` it, then `/confirm` the code. Within a minute of that (not while
APEX is paused) the `project-removals` job does it, and Austin tells you (`src/project_removal.py`).

| | Parked | Removed |
|---|---|---|
| Where you see it | still on the Projects page | only under Removed projects, at the end of that page |
| Its tasks, findings and requests | out of most pages, until you ask for them | out of every page, list, count and search |
| Its monthly costs | in the totals | out of the totals; a bill only it used counts as shared |
| Scheduled jobs and its documents | go on | leave it alone |
| Asks for your OK | no, a stage like any other | `/approve` and a code |
| Undo | pick another stage | Bring back, or `/project KEY restore` |

- **Nothing is deleted.** The project gets a date in `deleted_at` and keeps everything else. Its folder on this PC
  and its repo on GitHub are never touched, and no service is cancelled: what is paid for elsewhere goes on. If Grok
  reviews its repo, it goes on with that until `/grok remove owner/name`.
- **Bringing it back** needs no code, since it only undoes: Bring back on the Projects page, or `/project KEY
  restore`. `/project removed` lists what is out. An idea that became the project goes back to its approved spec when
  it is removed and comes along again, unless you went on with the idea meanwhile.
- **What doesn't come back:** requests about it that still wait for your OK when it leaves are cancelled, and stay
  so. Austin names them. So does a removal you approved that never got its turn, because the project left another way.
- **Forge first:** while it has a request of the project in hand, or the project is being put on GitHub, APEX
  refuses, and says what to wait for or cancel. An open pull request stays open. APEX's own project (`APX`) can't be
  removed.
- **Its key stays its own**, so that it can come back with it. Only `/build ref repo key=KEY` can give it to another
  project, and the request says so; then the old one can't come back while that one is there.
- **What happened stays:** the activity feed, old approvals, model calls and purchases on the Costs page, and reviews
  that were already written still name it. Settings in `.env` that name its key are passed over.

`GET /api/projects/{id}/removal` says what it would do or what is waiting, `POST` files the request,
`POST /api/projects/{id}/restore` brings it back and `GET /api/projects/removed` lists them. `DELETE
/api/projects/{id}` does it at once, also to `APX`, without a request: nothing in APEX uses it. Your own login
may, and so may Austin's own key (`APEX_OWNER_BOT_KEY`), which APEX takes for you. No other key may.

## Prototype scorecard

How a new build turned out (original plan §12.11), on five lines from 1 to 10, where higher is better:
leverage, quality, speed, monetization and maintainability. It is under the projects on the Projects page
and at `GET /api/prototype-scores`; press The five lines for what each value rests on. A new build is a
project whose main branch had its first commit at most 90 days ago, as its checkout on this PC says. The
day it came into APEX says nothing about that. Parked and retired projects and plain ideas have none.

| Line | Points for |
|---|---|
| Leverage | 6: known parts (the reuse registry's patterns) that another of your projects has too, all from three on. 4: parts of it that are in the reuse registry, all from two on |
| Quality | 5: no critical or high problem open and nothing hosted down (2.5 less for each critical one or part down, 1 for each high one). 5: the checks on its main branch pass |
| Speed | 10: live within 14 days of its first commit, none from 90. Until it is live the days so far count, once there are more than 14, for 6 at most |
| Monetization | 6, once it is live or earns: it earned something in 30 days (4), and that covers its costs. 4: its code takes payment or has affiliate links (2 when only its documents name a way to earn). Left out for infrastructure and governed systems |
| Maintainability | 4: how complete its documents are, one less for each that its code left behind. 3: a test file for every ten code files. 3: three outside services at most, none left at ten |

The score is the average of the lines times 10. From 70 the build went well, from 45 it is mixed, below
that it needs work. With it comes one next step: what is broken now, or else what costs the most points.
The plan names only the five lines, so the points and limits are a first choice, all of them in
`src/prototype_rules.py`.

**What isn't known** is said and never guessed: a line needs more than half of its points known, and the
score three fifths of the lines, or there is only what is missing. A host that wasn't read lately, or that
doesn't say whether a part is up, leaves that unknown too. APEX knows the day a project went live
only when it looked at it at most two days before, and it forgets a day that was taken back within three:
that was a mistake. Income that only the documents name may be an estimate, so it is said to be theirs and
counts once the project is live. Findings about money, visitors, ideas or documents don't count for quality.
What a daily finding only repeats (a part that is down, a failing check, a known issue) counts once.

**Your own values.** Change on a line sets yours, which counts instead of the one worked out until you
press Drop mine.

The hourly `prototype-scores` job reads the main branches, with git and without fetching, and has the
local model (never an outside one) put a new result into two sentences. A sentence is only kept when it
is about lines that belong there and has no number, no judgment and no word of substance that isn't in
their facts; without one, or once those facts have changed, the plain summary is all there is. Nothing
here changes a project.

    .venv/bin/python -m src.prototype_score               # every new build; saves nothing
    .venv/bin/python -m src.prototype_score DCL           # one project, new or not
    .venv/bin/python -m src.prototype_score DCL --words   # the same, worded by the local model
    .venv/bin/python -m src.prototype_score --save        # what the job does, now

## Google (Calendar and Gmail, read-only)

`src/integrations/google.py` reads Google Calendar and Gmail with the scopes
`calendar.readonly` and `gmail.readonly` only. The login script also asks for
`webmasters.readonly` and `analytics.readonly` for the Search Console and GA4 ingestors (Service
ingestors); Calendar and Gmail work without them. `list_events(days=7)` returns the primary
calendar's upcoming events. `list_recent_emails(n=10)` returns the newest inbox emails, with
subject, from, date and snippet only, never the body. Nothing sends or edits. The helpers are
synchronous; from async code, call them with `asyncio.to_thread`.

Log in once (the OAuth "Desktop app" client file goes in `~/.config/apex/google-client.json`):

```sh
.venv/bin/python scripts/google_auth.py
```

It listens on `localhost:8765` for Google's answer, saves the login to
`~/.config/apex/google-token.json` (mode 600), and prints the account and scopes granted, never
a token. While the Google app is in Testing mode, a login lasts 7 days. After that the helpers
raise `GoogleAuthError` with "rerun scripts/google_auth.py". Publishing the app ends that: it
needs the public homepage and privacy page at <https://lazerhal.dev>, which
[infra/site](infra/site/README.md) serves, and that README has the Google Cloud steps. The privacy
page says what APEX reads and keeps, so a change to what the Google helpers read changes it too
(`tests/test_site_setup.py` checks that it names every scope asked for).

In Telegram, Austin (owner chat only) takes two Google commands:

- `/today`: today's and tomorrow's calendar events (time, title, location).
- `/inbox`: the 10 newest inbox emails as sender, subject and time, plus a one-line snippet.

Times are in `APEX_TIMEZONE` (an IANA name, default `America/Chicago`). Both are read-only. The
email text goes only into the reply: it is not stored in the database and never reaches Scout
or NVIDIA. If the login has expired, Austin replies "Google login expired. Run
scripts/google_auth.py at the keyboard".

### Morning brief

With `MORNING_BRIEF_TIME=07:00` (HH:MM in `APEX_TIMEZONE`) in `.env`, Austin sends the owner a
brief each day at that time. It holds today's calendar events, the emails from the last 24
hours (sender and subject only, out of the 10 newest), what needs attention (open machine
alerts, CI failing on a project's default branch, a GitHub read that fails or is out of date,
approval requests and Grok lessons waiting for you), Oracle's findings of the day (each with its next
step), what APEX did automatically (L4 approvals) in
the last day with how to undo each where it can be, Forge's change requests that are open or ended since
yesterday, each project's open pull requests with their CI (as the GitHub ingestor last read
them), open and critical tasks, new ideas, and each project's documents score. It only reads
the API's own lists (`/api/machine/alerts`, `/api/integrations`, `/api/findings/daily`, `/api/approvals`,
`/api/grok`, `/api/change-requests`, `/api/dashboard/summary`, `/api/projects`). `/brief` sends it
at once.
Empty (the default) means no brief at the set time; `/brief` still works. If the calendar, the
email or any part from the API cannot be read, that part is one line and the rest still comes. A network error from
Telegram is tried 3 times, 5 minutes apart (or as long as Telegram asks); a refusal such as a
blocked bot is not tried again. If the PC was asleep and the brief is more than 3 hours late, that
day's brief is skipped. The bot reads the setting at start: restart `apex-bot` after changing it.

### Replies that time out

A reply to one of your messages that times out on the way to Telegram, or whose connection drops,
is sent again after 1 and 4 seconds (`src/telegram_bot/sending.py`). If Austin could not
connect at all, Telegram never got the message, so sending it again can't show it twice. If only
Telegram's answer was lost, the reply may be there already, and Telegram has no way to ask: it is
sent again once, so now and then you may see one twice. Austin waits up to 10 seconds for an answer
before counting it as lost. The next command waits meanwhile, so no try starts more than 20 seconds
after the first. After the last try the log says `Reply given up`. The
notices and the morning brief keep their own retries.

### Plain-language requests

A message that is not a command but reads as one is handled as that command
(`src/telegram_bot/plain.py`): "what's on my calendar" runs `/today`, "how's APX doing" runs
`/project APX`, "add a task to APX: fix the login page" is `/task APX fix the login page`. A
project can be named by its key, its name ("gear game daily"), or its key spelled out ("A P X").

- **Only reads** (`/status`, `/projects`, `/project`, `/summary`, `/missing`, `/task KEY`,
  `/note KEY`, `/costs`, `/bought KEY`, `/today`, `/inbox`, `/approvals`, `/brief`, `/gpu`, `/mode`, `/ups`,
  `/forge status`): Austin says which command (`→ /today`) and runs it.
- **Changes something** (`/task`, `/note`, `/bought`, `/idea`, `/forge`, `/scout`, `/mode <mode>`, `/gpu
  gaming|using|clear`, `/pause`, `/resume`, `/shutdown`, `/reboot`, `/new`): Austin shows the
  command and does it only when you type `yes` (or `no` to drop it) within 5 minutes. Any other
  message drops it. The command then runs through its own handler, exactly as if you had typed
  it, with its own checks and approval levels: `/shutdown` still files its L3 request, which
  still needs `/approve` and `/confirm`.
- **Never from plain words:** `/approve`, `/reject`, `/confirm` and `/promote`. A misheard
  number would decide the wrong request, so Austin asks you to type them.
- **A part missing** ("add a task: buy coolant"): Austin asks which project, and a reply of just
  its key (or its name) finishes the request, which then waits for your yes like any other.

Only a typed `yes` or `no` answers (punctuation aside: "Yes," counts), and only one sent after the
question: a yes that was already on its way while a memo or the local model was worked out does
not answer the new question. Any command you send drops a request waiting for a yes.

Everything else goes to Hermes, as before. When the rules find nothing but the message starts
like a request ("jot", "remind", "add", ...) or names a project, Austin first asks the local
model (`local` in LiteLLM, on this PC, as an interactive GPU job: `POST /api/austin/understand`,
logged as `austin.understand` in `model_runs`, without the text). Its answer is checked by the
same rules and always shown first, even a command that only reads; an answer that is not one good
command goes to Hermes. A project whose name is one of the rules' own words ("Status") is named
by its key. `PLAIN_LANGUAGE_MODEL=false` keeps it to the rules;
`PLAIN_LANGUAGE=false` sends every message that is not a command to Hermes, as before.

### Voice memos

Send Austin a voice memo (up to 5 minutes; an audio file or a forwarded track is not a memo and is
ignored; a memo whose length can't be read is refused before it is opened) and it replies with
what it heard ("Heard: ..."), then
handles the words like a typed message: a request as above, anything else to Hermes. A spoken
"yes" never confirms anything: only a typed one does. A memo sent as a reply to a question about an
idea is the answer to it ("/idea" below). The words are worked out on this PC by
faster-whisper (`POST /api/austin/transcribe`, `src/voice.py`); nothing is sent to an outside
service, the audio goes to the worker through a pipe and is never written to disk, and the words
are not stored by it (a `hermes.transcribe` row in `model_runs`, without them).

faster-whisper runs in a process of its own (`src/voice_worker.py`), one per step, so a step that
hangs is killed (fetching the model: 30 minutes; a memo: 10) and its card memory goes with it.
The model's weights are fetched first, outside any GPU turn. Then the memo waits for its turn with
the GPU broker as an interactive job and runs on the card when it has `VOICE_GPU_FREE_GB` (2) free
next to what Ollama keeps loaded; otherwise, while you are gaming (`/gpu gaming`), or if the card
fails (no CUDA libraries, out of memory, too slow), it runs on the processor, which is slower.

It needs faster-whisper, which is not in `requirements.txt`:

```
pip install -r requirements-voice.txt
```

then restart `apex-api`. The first memo downloads the model (`VOICE_MODEL`, default
`large-v3-turbo`, about 1.6 GB) from Hugging Face once; later memos read it from the cache. For
the GPU, faster-whisper also needs NVIDIA's cuBLAS and cuDNN 9 for CUDA 12 (see faster-whisper's
README); without them memos still work, on the processor. Settings: `VOICE_DEVICE` (`auto`,
`cuda` or `cpu`), `VOICE_LANGUAGE` (`en`; empty to work it out from each memo).

### Pictures and receipts

Send Austin a photo or a screenshot (a photo, or a JPEG or PNG as a file) and it says what the
picture shows and which words are in it. What you write under it decides what is read:

- **Nothing:** what it shows. On a screen, also any error or broken-looking part. A picture that
  turns out to be a receipt is read as one.
- **A question** ("which test failed?"): the answer, from the picture.
- **"receipt"** (or "invoice"): the shop, the date, each item, tax, tip and total. Sums check the
  reading: when the items don't come to the subtotal or total, the total isn't the subtotal, tax and
  tip, or the date is odd, Austin says what to look at on the receipt itself.

Nothing is booked by itself. When a receipt in US dollars was read with its shop, date and total, and
nothing to check, Austin offers to book it in Ledger (Things bought once): send the project's key,
look at the `/bought` line it shows, then type `yes`. One that shows only a `$` is offered too, with a
line that says to book it only if that means US dollars. Any other receipt he offers to keep as a
project's note, in the same two steps. Pictures are read one at a time. In an album, what you write
under it counts for every picture, and a receipt is only read: send it on its own to book or keep it.
Words in a picture are only ever shown. They are never run as a command, passed to Hermes or taken as
a yes.

The picture is read on this PC by `qwen3-vl:8b-instruct` in Ollama (`vision` in LiteLLM,
`src/vision.py`, `POST /api/austin/picture`), and the call is refused for a model that is not on this
PC. The picture is not written to disk, and what was read is not stored or logged: `model_runs` gets
an `austin.picture` or `austin.receipt` row without it. It waits for the GPU like Austin's other
replies (see GPU broker), so `/gpu gaming` pauses it. The model's answer can be wrong, as with any
model: it is told to say when something can't be read, not to guess.

A picture can have 9 million pixels (a 4K screenshot). A larger one is refused with that reason: send
it as a photo, which Telegram makes smaller, or cut out the part that matters.

**Setting it up (once).** Until step 1 every picture gets a reply that says what to run.

1. Get the model (6.2 GB): `ollama pull qwen3-vl:8b-instruct`
2. After the deploy, let LiteLLM and APEX's key know it:

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose restart litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
   ```

   It says `apex: ready` and `hermes: ready`.
3. Check: both lines end in `ok`.

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.vision check
   ```

By hand, `.venv/bin/python -m src.vision read <file>` prints what a picture shows, with `--ask "..."`
for a question and `--receipt` for a receipt. It saves nothing.

Why this model: it is made for documents and screens, has the Apache 2.0 licence, and its
`-instruct` build answers without a thinking step first. The card holds one model at a time, so it
takes turns with the others rather than sitting beside them; what it takes on the card is an estimate
in `src/gpu_broker.py` until it is measured (`infra/ollama/README.md`). To try another one, change it
in `src/llm.py`, `src/gpu_broker.py` and `infra/litellm/app/config.yaml`.

## Logs and secrets

The API, the bot and the worker call `src/log_safety.install()` at start. It sets the `httpx`
and `httpcore` loggers to WARNING, because httpx logs every request URL at INFO and a Telegram
Bot API URL contains the bot token. As a backstop it also redacts anything shaped like
`bot<digits>:<token>` from every log line (message, arguments and tracebacks) from any logger,
and so for Cloudflare tunnel tokens and JWTs (anything that starts `eyJ`) and the value after
`--token` or `TUNNEL_TOKEN=`. The Forge worker's redaction of child-process output hides them too.
If a token was logged before this change, it is still in the old logs: rotate it with
BotFather (`/revoke`) and clear or rotate the logs.

## Rotating the Cloudflare tunnel token

`cloudflared service install <token>` puts the token in the unit's `ExecStart`, so it shows in
`ps aux`, `/proc/<pid>/cmdline`, `systemctl show` and `systemctl cat`. The drop-in
`infra/cloudflared/token.conf` replaces that `ExecStart` with
`cloudflared --no-autoupdate tunnel run --token-file /etc/cloudflared/tunnel.token`: cloudflared
reads the token from a root-only file, so `ps` shows only the path, and nothing logs it.
`--token-file` needs cloudflared 2025.4.0 or later (this PC has 2026.6.1). On an older one, install
`infra/cloudflared/older-cloudflared-token-env.conf` as `token.conf` instead: it passes the token
as `TUNNEL_TOKEN` through `EnvironmentFile=/etc/cloudflared/tunnel.env` (one line,
`TUNNEL_TOKEN=<token>`), which also keeps it out of `ps`, and `systemctl show` does not print an
environment file's contents. APEX itself never needs the token, so it is not in `.env`.

The token goes only into that file. It is typed in with `read -s` and handed to `sudo tee` on its
input (`<<<`), so it never shows on screen, in the shell history or in `ps`, and is never an
argument to a command.

1. Check the version (2025.4.0 or later uses `token.conf`) and where cloudflared is (the drop-in
   runs `/usr/bin/cloudflared`; if this says another path, change the drop-in's last line to it):

       cloudflared --version
       command -v cloudflared

2. In the Cloudflare dashboard: Networking, Tunnels, your tunnel, Overview, Tunnel token card,
   **Rotate token**. If the old token may have leaked, tick **Also disconnect existing replicas**:
   the tunnel is then down until step 4 is done. Copy the new token.
3. Save it in Bitwarden.
4. Write it to the root-only file, install the drop-in, take the old token out of the original
   unit file, and restart (from `~/repos/apex-control`, after `git pull`):

       sudo -v
       sudo mkdir -p /etc/cloudflared
       sudo install -m 600 -o root -g root /dev/null /etc/cloudflared/tunnel.token
       read -rsp 'New tunnel token (paste from Bitwarden; nothing shows): ' TOKEN; echo
       sudo tee /etc/cloudflared/tunnel.token >/dev/null <<<"$TOKEN"; unset TOKEN
       sudo install -D -m 644 -o root -g root infra/cloudflared/token.conf \
         /etc/systemd/system/cloudflared.service.d/token.conf
       sudo sed -i -E 's#--token[[:space:]=]+[^[:space:]]+#--token-file /etc/cloudflared/tunnel.token#' \
         "$(systemctl show -p FragmentPath --value cloudflared)"
       sudo systemctl daemon-reload
       sudo systemctl restart cloudflared

   The `sed` line swaps `--token <old token>` in the original unit
   (`/etc/systemd/system/cloudflared.service`) for the same `--token-file`, so the old token is
   no longer on disk there and the unit is right even without the drop-in. Run again, it changes
   nothing.
5. Check (each count must be 0; the brackets stop `grep` from finding its own command line):

       sudo stat -c '%U %G %a' /etc/cloudflared/tunnel.token      # root root 600
       ps aux | grep '[c]loudflared'                               # ... --token-file /etc/cloudflared/tunnel.token
       ps aux | grep -c '[e]yJ'                                    # 0
       systemctl show cloudflared | grep -c '[e]yJ'                # 0
       systemctl cat cloudflared | grep -c '[e]yJ'                 # 0
       sudo journalctl -u cloudflared --no-pager | grep -c '[e]yJ'  # 0 (cloudflared never logs it)
       systemctl is-active cloudflared                             # active
       sudo journalctl -u cloudflared --since '5 min ago' --no-pager | grep -c 'Registered tunnel connection'

   The last count should be 1 or more (usually 4), and the dashboard should show the tunnel as
   Healthy. If cloudflared fails with "Failed to read token file" or "Provided Tunnel token is not
   valid", repeat the `read` and `sudo tee` lines of step 4 and restart.
6. Old copies of the old token are dead once it is rotated, but worth removing. Each command
   prints a count, never the token:

       grep -c '[e]yJ' ~/.bash_history                             # the old `service install` line
       grep -c '^CLOUDFLARE_TUNNEL_TOKEN=.' ~/repos/apex-control/.env

   If the first is not 0: `history -c; sed -i '/[e]yJ/d' ~/.bash_history` (`history -c` in every
   open shell, or one writes the line back when it closes). If the second is not 0:
   `sed -i '/^CLOUDFLARE_TUNNEL_TOKEN=/d' ~/repos/apex-control/.env` (APEX does not read it).

Next time, only steps 2 to 5 are needed (the drop-in is already in place): rotate, save to
Bitwarden, the `sudo -v`, `read` and `sudo tee` lines, then `sudo systemctl restart cloudflared`
and the checks. With the older-cloudflared drop-in, the file is `/etc/cloudflared/tunnel.env`
and its one line is `TUNNEL_TOKEN=<token>`. Create it root-only first, then write it, in place of
the two `tunnel.token` lines (`install` and `tee`), and check it the same way:

    sudo install -m 600 -o root -g root /dev/null /etc/cloudflared/tunnel.env
    sudo tee /etc/cloudflared/tunnel.env >/dev/null <<<"TUNNEL_TOKEN=$TOKEN"; unset TOKEN
    sudo stat -c '%U %G %a' /etc/cloudflared/tunnel.env       # root root 600

## Telegram commands (BotFather `/setcommands`)

Send BotFather `/setcommands`, pick the bot, and paste this list:

```
status - Portfolio summary
projects - List projects
project - One project and its unfinished tasks: /project KEY; /project KEY remove or restore takes it out or back
task - Add a task: /task KEY title, or /task KEY for the unfinished ones
note - Add a note: /note KEY text, or /note KEY for the last ones
decide - Log a decision: /decide KEY what because why, or /decide KEY for the ones that stand
summary - Last handoff, documents score and open tasks: /summary KEY
missing - What a project's documents still lack: /missing KEY
idea - Log an idea: /idea your idea; /idea ref for what is known of one
build - Where each idea stands: /build; go on with one, from a spec to its first build: /build ref
recommend - Open findings: /recommend or /recommend KEY; /recommend ref status marks one
weekly - What happened in the last 7 days: /weekly, or /weekly days
friction - What keeps getting in the way: /friction, or /friction KEY text to log something
costs - Costs and income, last 30 days
bought - Things bought once: /bought, or /bought KEY amount shop to book one
forge - Queue a Forge change request: /forge KEY request, /forge status, /forge cancel KEY-n, or /forge hide KEY-n
approvals - What is waiting for your yes or no
approve - Approve a request: /approve A-n, optionally with a note
reject - Reject a request: /reject A-n, optionally with a reason
confirm - Finish approving an L3 request: /confirm A-n code, within 60 seconds
promote - Move an action type up a level after a clean record: /promote type
ventures - Drafts for your OK: /ventures, or /ventures A-n for one to copy
lead - Draft a message for the machine shop: /lead reply their message; /lead shows the other ways
pause - Pause APEX: no new builds, no overnight batch, nothing approved automatically
resume - Go on after /pause
gpu - GPU work: /gpu, /gpu gaming [hours], /gpu using [hours], or /gpu clear
mode - Machine mode: /mode, or /mode normal, quiet, covert or high
fans - How each fan profile does and what to change in it: /fans, /fans done quiet, /fans skip quiet
shutdown - Shut the PC down: you approve, then confirm a code
reboot - Restart the PC: you approve, then confirm a code
ups - The UPS and power events: /ups, or /ups cancel to stop a safe shutdown
grok - Grok's repos and lessons: /grok, /grok add owner/name, /grok lessons, /grok ok L-n or L2-L9
scout - Research a question: /scout question; or scan a live project: /scout growth KEY, /scout competitors KEY
new - Start a new conversation with Hermes
today - Today's and tomorrow's calendar events
inbox - The 10 newest emails
brief - The morning brief now
help - Show the command list
```

A command pasted from elsewhere can carry an invisible character in front of the `/` (a
zero-width space, a byte order mark, a no-break space, or spaces), and Telegram then does not
treat it as a command. Austin strips those characters from the owner's message and runs the
command. If the text still is not a command, it replies "That looks like a command, but
something invisible was in front of the /. Try typing the / yourself."

For debugging, the bot logs every update it receives at INFO: the update id, the chat type,
whether the sender is the owner, and only the first word of the text (invisible characters in
front of it are shown as escapes such as `​`), never the rest. A first word can still be
a secret if someone sends a lone word, so do not paste secrets into the chat.

### /recommend, /weekly and /build

- `/recommend` lists the open findings of every live project (`GET /api/findings`), most severe
  first, each with a 6-character ref; `/recommend KEY` lists one project's. `/recommend ref status`
  marks one (reviewed, accepted, in-progress, done, rejected or new), as the Findings page does.
  `/recommend today` is Oracle's list of the day with its evidence (Daily findings, below).
  Findings are L1: APEX only suggests, and marking one records what you decided.
- `/weekly` (or `/weekly 14`, 1 to 31 days) counts what happened, from `GET /api/weekly`: per live
  project the tasks finished (with their titles) and added, notes, handoffs, Forge change requests
  opened, merged and failed, and new findings; then ideas logged, approval requests decided, and
  model calls with their cost. Nothing is written and no model is asked. `/weekly review` sends the last
  review Oracle wrote (Oracle's weekly review, above).
- `/build` shows where every idea stands, its score and what comes next ("From an idea to a first build" and
  "Idea scores", below). `/build ref` files an `idea.to_spec` request (L2,
  `POST /api/ideas/{id}/build`); once you approve it, the `idea-specs` job (every 5 minutes, two at
  a time, not while APEX is paused) asks the local model on this PC, never an outside one, for a
  short build spec, keeps it on the idea, marks the idea `spec_ready`, and Austin tells you.
  `/build ref` then shows the spec. While the GPU is held (`/gpu`) it waits. A spec the model
  gives none for (an error, a timeout, an empty answer) is tried again in the next rounds, 12 tries
  at most, then the request ends as failed without counting against `idea.to_spec`; so does one
  whose idea was deleted or moved on meanwhile. What you do with the spec then is under "An idea's
  build spec", below, and the repo after that under "A repo from an approved spec".

### From an idea to a first build

An idea goes through these steps, and nothing goes on to the next one by itself: each has a gate that only
you open (`src/idea_gates.py`).

| Step | What you send | What it waits for |
|---|---|---|
| Idea | `/idea ...` | your answers to Austin's questions, if you like |
| Spec | `/build ref` | `/approve`, then you read it: `/build ref approve 1` |
| Repo and project | `/build ref repo` | `/approve`, and `/confirm` with the code |
| On GitHub | `/build ref repo github` | `/approve`, and `/confirm` with the code |
| First build | `/build ref start` | `/approve`, then you merge the pull request |

`/build` lists what waits for you first, each with its next command, then what APEX is working on, the
backlog and what is built. The Ideas page says the same under each idea, and Wait for you counts them
(`GET /api/idea-gates`). It is worked out from what each step keeps, so it is never behind.

- **Not now:** `/build ref backlog` keeps an idea for later, `/build ref drop` lets it go (`rejected`; it
  stays readable), and `/build ref resume` picks either up again, with the spec and the approval it had.
  The Ideas page has a button for each. Setting an idea aside ends the requests and questions that were
  open for it. `/build ref` on one in the backlog that has no spec yet asks for the spec right away. An
  idea that became a project is past this: park or remove the project.
- **The first build:** `/build ref start` takes the first open task of the new project (`/build ref start
  T-002` another one) and files a request that shows word for word what Forge would be told. It is a code
  change, so L2 (`forge.code_change.first_build`), and it always waits for your OK, also if
  `forge.code_change` ever moves up. Once you approve it, the `idea-scaffolds` job queues it like any `/forge`
  within a minute (not while APEX is paused), unless the task or the project changed since you read it
  (`src/first_build.py`). Forge opens a pull request, and from then on you use `/forge`. A build that failed
  or was cancelled can be asked for again.
- **Forge's own GitHub login** (`FORGE_GH_CONFIG_DIR`) doesn't see a new private repo by itself: invite that
  account with write access on GitHub (the repo's Settings, Collaborators) before the first build, and
  accept it there. Otherwise the build fails with git's reason, and you can ask again.

### The Workflow page

The Workflow page (`/dashboard/workflow`) shows every job on its way: Idea, Spec, Your OK, Build, Review, Live.
A job is an idea, or a change request for Forge; an idea and its first build are one job, under the idea's
title. Orange waits for your OK, blue is being worked on now (the line to the next stage runs), red needs a
look. A job that gets further glides to its new stage while you watch.

Each part is read from what the steps keep (`GET /api/workflow`, `src/workflow.py`), and the page changes
nothing. A card leads to where you decide: the Approvals page, the Ideas page or the pull request, because an
approval is for the whole text of its request and a card has no room for that. Approvals that belong to no job
(a newsletter, a machine mode) are counted above the stages. Merged and failed requests stay for 14 days;
hidden ones, parked projects, the backlog and dropped ideas are in no stage.

What it can say about the last two stages is what APEX can see:

- **Review:** whether the pull request is still open and how GitHub's checks stood at the GitHub ingestor's
  last read, up to 30 minutes ago. What Grok, CodeRabbit or Greptile said is only on the pull request.
- **Live:** whether the pull request is in the version that runs. For APEX that is the commit in its own
  folder and in what the last finished `apex-deploy` left: until then the card says it isn't deployed yet.
  For a project on Railway or Render it is the commit the service names, looked up in the project's
  checkout (`local_path`). Where that can't be read, or the merges keep no pull request number, the card
  says "Merged" and that APEX can't tell, and a service whose last read failed or is old is never called
  live. A failed deploy counts against a job only if it had the job's pull request, and one that GitHub's
  Revert button took back is no longer called live.

The page looks again when the event stream brings something about a job, and once a minute besides. During a
game (`/gpu gaming`, or Morpheus sees one) or a shutdown it closes the stream, looks once a minute and nothing
on it moves. In a hidden tab it does nothing, and a device that asks for less motion gets none.

There is nothing to set up.

### /idea: idea intake

Tell Austin an idea in your own words: `/idea ...`, "I have an idea for ..." (typed or as a voice
memo, then `yes`), or New idea on the Ideas page. It is kept word for word, and Austin then asks
about what it leaves out, one short question at a time (`src/idea_intake.py`).

- **The fields** are the problem, who it's for, the first version, how it could earn, its limits, how
  people find it, and why you. The local model on this PC (`local` in LiteLLM, logged as
  `idea.intake` in `model_runs`) reads the idea and gives, for each, either your exact words or a
  guess and a question. The code checks that such words really are in your text; anything else is
  marked as a guess, in Telegram and on the Ideas page. Ideas never go to an outside model.
- **Answering:** reply to the question's message in Telegram (swipe it, or right-click and Reply),
  typed or as a voice memo. Reply `skip` or `stop` for that. Only a reply counts: any other message
  or command goes where it always goes, also while a question is open. A second reply to the same
  question changes your answer, and Austin says what it was.
- At most five questions come in one go. `/idea ref` shows what is known, `/idea ref ask` goes on
  with what is still open (also for an idea from before intake), `/idea ref stop` ends the
  questions, and `/idea ref money <text>` sets a part yourself (`problem`, `audience`, `version`,
  `money`, `limits`, `reach` or `fit`).
- **Without the local model** (it is down, or the GPU is held or busy for a minute), the questions
  are fixed ones and nothing is guessed.
- Everything is on the idea (`ideas.clarification_state`), and a question's last line says which one
  it is, so the questions go on after a restart and an answer works days later. Only what you send in
  the seconds the bot itself restarts is dropped, like any message then: reply again. The bot asks
  `GET /api/ideas/intake/due` every 15 seconds what to send next.
- `/build ref` gives the local model your answers along with the idea. Answers you send after the spec
  is drafted are kept but aren't in it: Austin says so, and `/build ref redo` drafts it again with them.
  Ideas from before intake are left alone until you ask.

### An idea's build spec

Once `/build ref` has drafted a spec, it waits for you, in Telegram and on the Ideas page (open the
idea, then Read the spec):

- **Approve it:** `/build ref approve 2`, with the version you read, or Approve this version. The
  idea is then `spec_approved`, and that is what its repo starts from (below). Nothing else happens.
- **Have it changed:** `/build ref redo <what to change>`, or Ask for another draft. That files an
  `idea.to_spec` request like the first one (L2, so `/approve` it); the local model then writes the
  spec again with that change and leaves the rest. Without a change it starts over from the idea as it
  is now, for when you have told Austin more about it. Asking again replaces a request that still
  waits for your OK.
- **Change it yourself:** Edit, on the Ideas page.

Every draft and every edit is a new version, and it always takes your approval back. The ten before
it are kept: `/build ref v1` shows one, and the Ideas page can bring it back. When you edit or approve
the spec while another draft is asked for, that request ends, so a draft never replaces your own word.

A spec has seven sections (`SECTIONS` in `src/idea_spec.py`). A draft that leaves one empty is tried
again, three times in all; then it is kept, and the empty ones are named. It can't be approved until
something stands there ("None" will do).

The local model works from the idea and, where they are there, from what you answered when Austin asked
about it and from its score's explanation; never from another model's guesses. Everything is on the
idea: the newest text in `structured_description`, the rest in `clarification_state` under `spec`. The
page uses `/api/ideas/{id}/spec` (`src/api/routers/idea_specs.py`); only you can change or approve.

### A repo from an approved spec

Once you have approved a spec, `/build ref repo` works out the project it would become and files an
`idea.scaffold` request that says exactly what will be made: the name, the project key, the type, the
folder and every file (`src/scaffold.py`). The Ideas page does the same under Repo and project, and
shows what is in each file. Nothing is made until you `/approve` it and `/confirm` the code (L3, and
the type never moves up). About a minute later the `idea-scaffolds` job:

- makes the folder in `~/repos` (`SCAFFOLD_DIR`), a git repo with the starter files in one commit;
- registers the project in APEX, in planning, with the spec's first steps as its tasks;
- links the idea to it (`promoted`), and Austin tells you.

To choose something yourself, ask again with it; the new request replaces the one that waits:

    /build 3fa2c1 repo key=QTR name=Quote tracker type=saas folder=quote-tracker

No project can have `GROK`, `LITE`, `HIDE` or `TODAY` as its key: Austin reads those as words of a command
(`/forge grok ...`), so the project could not be named there.

What you read is what is made: the job works it out again and compares it with the text you approved.
When the spec, the templates or anything else changed since, it makes nothing and says so, in Telegram and
on the Ideas page. It never
writes over a folder, a repo or a project key that is there. A try that fails takes away what it made and
drops `idea.scaffold` to L1 like any failure (`/promote idea.scaffold` brings it back to L3); one that APEX
was stopped in is cleared up and done again. While APEX is paused it waits. When you remove the project (Removing a
project, above), the idea goes back to its approved spec and can become one again; the folder stays, and the next one
is called `quote-tracker-2`.

**GitHub** is a step of its own, for when you want it: `/build ref repo github` (or Put it on GitHub on the
Ideas page) files a request (`idea.scaffold.github`, L3 too) for a new repo of the same name under
`GITHUB_USERNAME`, always private, with the main branch as it is at that moment. It uses the `gh` login of
the user the API runs as, which has to be allowed to make repos. If a repo of that name is there, or the
folder has a remote already, APEX leaves it alone. Every version of every file that would go up is looked
through for keys and passwords first. It deletes nothing on GitHub: when a push fails, Austin says what to
look for. The repo's address goes into APEX, not into the files of the repo.

**The files** (`src/scaffold_files.py`): `docs/` and `APEX.md` as Scribe writes them, filled in from the
spec, with *Missing* where it says nothing; the spec itself in `docs/spec.md`; a `README.md`, `CLAUDE.md` and
`.gitignore`; and whatever else the type's folder in apex-project-templates has, from the checkout in
`~/repos/apex-project-templates` (`SCAFFOLD_TEMPLATES_DIR`) as it last got it from GitHub. In a template's
Markdown, `[Project Name]`, `[repo]`, `[stage]` and the made-up APEX ID are filled in. The templates' own
`APEX.md` and `docs/project-overview.md` are not used: they are in an older form that APEX can't read back,
and the SaaS one states DIY Cutlist's facts. A file that looks like it holds a key or a password stops it.
There is no code to start from yet: a template that gets some passes it on as it is.

### /friction: Oracle's friction log

What keeps getting in the way, in every project, in one list (`src/friction.py`, `GET
/api/friction`, the Friction log on the Findings page). It holds four kinds of thing: what hurts
users (`pain`), bugs, what annoys you (`annoyance`), and what keeps people from using something
(`adoption`). They come from

- what you log: `/friction APX deploys take too long`, or the line on the Findings page. Start the
  text with `bug:`, `user:` or `adoption:` for another kind than annoyance. Said again in similar
  words, it counts for the same item, and from the third time it is high; another number or letter
  (stage 3, stage 4) makes it another item. Only words are compared, so Austin says which item it
  counted for and gives the line that takes it out again, as an item of its own (`/friction ref
  split`, with nothing after it for the last one). `/friction ref again` counts a report once more
  however you word it;
- errors that repeat on the event bus (3 times or more: a scheduled job, Forge, Scout, voice
  memos), types of approval request you turn down or correct (twice or more; not the ones you asked
  for yourself and then turned down), and machine alerts that keep starting (3 times or more), each
  in the last 30 days;
- open findings about bugs, slow pages and visitors who stop short (Sentry, Plausible, PostHog),
  and the open known issues in each project's documents.

`/friction` lists it, worst first; `/friction KEY` is one project's. `/friction ref fixed` closes
an item. It comes back if you say it again, or, for what APEX counts by itself, once it repeats as
often again after that. `ignored` keeps what APEX counts away for good; one of your own reports
still comes back if you say it again. `open` takes either back. A finding or a known issue is
closed where it lives (`/recommend`, or `docs/known-issues.md`). A parked project's items are left out unless you ask for that project.

There is no table for it and no setting: a report is a note on the project with the tag
`friction`, so it also shows in `/note` and the handoffs (which go into the project's docs, public
for a public repo), and a mark is a `friction.marked` event. No model reads anything. Oracle's
daily look (Daily findings, below) reads this list (`friction_log()`) for what keeps coming back.

## Idea scores

Every idea gets a score from 10 to 100, with a recommendation: build now, research more, backlog or
reject (original plan §21). It shows on the Ideas page, factor by factor when you open an idea, and
in `/build`'s list. The rules are plain code in `src/idea_rules.py`: ten factors, each from 1 to 10,
where **higher is always better** (a 9 for complexity is a simple idea).

| Factor | Weight | Factor | Weight |
|---|---|---|---|
| Time to MVP | 10 | Distribution potential | 15 |
| Complexity | 10 | Maintenance burden | 10 |
| Personal fit | 10 | Strategic fit | 10 |
| Code reuse potential | 5 | Monetization likelihood | 15 |
| Cost to validate | 10 | Personal life improvement | 5 |

The score is the weighted average times 10. From 62 it says build now; from 50 research more, or
backlog when a test isn't cheap (cost to validate under 5); from 40 backlog; below that reject. The
plan names the factors and the recommendations but no weights or limits: those are a first choice. To
change them, edit `src/idea_rules.py` and raise `RULES` there; the next round works every score out
again without asking the model.

**Where the values come from.** The `idea-scores` job (every 5 minutes, three ideas at a time, not
while APEX is paused) asks the local model on this PC, never an outside one, when an idea is new and
when its text or your answers to Austin's questions change. While those questions are open it waits
for them, an hour at most since the last change. A value only counts when it is a whole number from 1
to 10, has a reason, and quotes words that really are in the idea (for code reuse and strategic fit,
also in APEX's list of projects and reusable parts). Code checks that and does the maths.

**What isn't known** stays unknown, never a middling 5. The score then comes from the factors that are
known, and the explanation says between which scores it could land; when that could change the
recommendation, it says research more and what to find out first. With less than 70 of the 100 points
of weight known there is no score, only what is missing. An idea of fewer than 15 different words
isn't sent to the model at all.

**Your own values.** Open an idea, press The ten factors, then Change. Your value counts instead of the
model's, also after Score again, until you press Drop mine. The model's suggestion stays beside it.

Scoring is `idea.score`, L4: the scores APEX gives by itself are in the morning brief, several of them
in one line, and each is on the Approvals page. It changes
nothing else about the idea. An answer that can't be used is tried again in the next rounds, 6 times at
most. When the model gives no answer at all (it is down, or too slow) the idea is tried again until it
has its score: once an hour after the sixth time, and once a day after about a day. Austin then says
which ideas have no score, in one message a day at most. The page says why, and Score again starts
over. A promoted, archived, rejected or killed idea keeps the score it had.

    .venv/bin/python -m src.idea_score               # every idea with its score
    .venv/bin/python -m src.idea_score a1b2c3        # asks the model about one; saves nothing
    .venv/bin/python -m src.idea_score a1b2c3 --save # the same, and keeps it

## Approvals

Anything in APEX that wants to act on something you should know about files an approval request
(`POST /api/approvals`, or `src.approvals.create` in process). Austin tells you about each new one
in Telegram, and the dashboard's Approvals page lists them. Its type (a dotted name such as
`scribe.doc_fix`) sets its level, from the master plan's "Approval levels by action type" table
(`ACTION_LEVELS` in `src/approval_rules.py`; a sub-type takes its parent's level, an unknown type
is L2):

| Level | What happens | What you do |
| --- | --- | --- |
| L1 Suggest | APEX recommends; it never carries it out (`apex_may_act` stays false) | act yourself; `/approve A-n` marks it seen |
| L2 Draft, then approve | APEX prepares it and waits | `/approve A-n`, or Approve on the dashboard |
| L3 Confirm, then execute | APEX acts once you confirm | approve, then `/confirm A-n code` (or the dashboard's Confirm) within 60 seconds |
| L4 Automatic | approved at once, logged, and listed in the next morning brief with how to undo it | nothing; while paused it waits like an L2 |

Never at any level (filing one is refused): live trading or moving real money, pushing to main,
merging (you merge every PR), sending private code or business data to outside models, and acting
on anything that needs a secret APEX does not have.

A requester may ask for a level that asks more of you (`max_level`), never less: an L3 type asked
for at L2 stays L3, with its confirm code. After it acts it reports
`POST /api/approvals/A-n/outcome` with `ok` or `failed` (not for an L1: you acted, not APEX); you
may mark a result `corrected`, also after an ok or a failure. A failure or a correction drops the
type back one level at once (L4 to L3, L2 to L1, and L3 to L1, never to L2, which would take away
the confirm code) and Austin says so. A sub-type (`sentinel.restart.retry`) shares its parent's
level and record. Only runs filed at the type's current level, since its last change, count: after
20 clean ones in a row Austin offers to move it up one level, which only you can do:
`/promote <type>`. Money, secrets, deploys, outreach, shutdown, reboot and new repos never move up,
nor do types outside the master plan's table. The one exception: after a failure drops shutdown,
reboot or new repos to L1, `/promote machine.shutdown` (or `machine.reboot`, `idea.scaffold`) brings
it back to L3, with its confirm code, and never higher. The dashboard lists every type's level and clean runs
(`GET /api/approvals/levels`).

A late or wrong code, or one sent from the other place (a Telegram code on the dashboard), ends
the confirmation and the request waits again; approve it again for a new code. Codes are stored
only as hashes and shown once.

Only the owner decides: the dashboard user `APEX_DASHBOARD_USERNAME`, or Austin passing on a
message from `TELEGRAM_OWNER_CHAT_ID` in its private chat. Austin drops everyone else, and the
API also refuses a bot call that does not name the owner. Edited Telegram messages decide
nothing. Anyone signed in may file, list, cancel or pause; only the owner resumes.

### Austin's own key (`APEX_OWNER_BOT_KEY`)

The owner-only routes (approve, confirm, reject, an outcome of corrected, promote a type, resume,
and a pause in the owner's name) take a call from Austin only with Austin's own key,
`APEX_OWNER_BOT_KEY`, in `X-Bot-Auth`, together with the owner's id in `X-Telegram-User`. The
shared `APEX_INTERNAL_KEY` is never enough for them, whatever header comes with it, so another
part of APEX that holds the shared key cannot decide in Hunter's name. Austin's own key also
works wherever the shared key does. It is at least 32 ASCII characters and must not be the same
as any other key. Set it in `.env`, which the API and the bot both read:

```
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
# APEX_OWNER_BOT_KEY=<that value> in .env, then restart apex-api and the bot
```

Without it, the API and Austin still start, but owner decisions come only from the dashboard:
Austin says so instead of sending them. Never put it in the Forge worker's, Hermes's or any
other part's settings.

`/pause` (or Pause on the Approvals page) stops new Forge builds, skips the overnight batch and
makes every new request wait for you. Builds already running finish. `/resume` goes on.

To try it at the keyboard: `.venv/bin/python -m src.approvals demo` files an L2 test request
that does nothing when decided; `--level L3` files one that needs `/confirm`, `--level L1` a
suggestion.

## Ventures

The business side of APEX (`src/ventures/`, the Ventures page, `/ventures` in Telegram): roles that say
what they see and prepare drafts for people outside, such as a post or an email. **Nothing here sends or
posts anything.** A draft waits for your yes, and one you approve is marked approved and ready for you to
copy. An approved newsletter also goes into Listmonk, as a draft campaign that only you can start.

| Role | Behind it | What it shows | What it drafts |
| --- | --- | --- | --- |
| CEO | Oracle | what waits on Oracle's list of the day, and the last weekly review | |
| CFO | Ledger | costs a month, income of the last 30 days, what renews within 14 days | |
| COO | Sentinel and Forge | failing checks, machine alerts, jobs that went wrong, Forge requests that failed or wait for your review | |
| CMO | the local model, Scout | how the last looks for promotion and newsletters went | how a live project could be promoted, and newsletter issues |
| CRO | the local model | which of the machine shop's facts aren't written down yet | messages to the shop's leads and customers, when you ask |

Each role also shows the approval requests that belong with it (`oracle` and `idea` with the CEO, `ledger`
and `money` with the CFO, and so on). They are decided on the Approvals page as always.

**A draft** is an approval request of type `outreach.<kind>` with its parts in
`proposed_action["draft"]`, so there is no table of its own. `outreach` is L2 for good: it waits for
your OK and never moves up. Austin sends you each new one with all of its words.

- Approve or turn down: `/approve A-n`, `/reject A-n <reason>`, or the page. A reason you give goes along
  with the project's next promotion drafts.
- Change the words while it waits: Edit on the page, or `/ventures A-n edit <new words>` (`subject` for an
  email's subject). The first version stays. Only you can change one, and an approved one stays as it is.
- Copy: the Copy button, or `/ventures A-n`, which sends the words in a message of their own. Then "I've
  posted it" takes it off the list (the request's outcome, `ok`).
- One nobody decides on expires after 30 days. Turning a draft down doesn't count in the friction log.

### Promotion suggestions

Every morning at 9:00 the `ventures-promotion` job (`src/ventures/promotion.py`) looks at the projects in
stage live that have an address and a description. Each gets one draft a week at most, none while its last
one waits, and four wait in all at most. Four ways take turns: a social post, a post for a forum or group, an
email to the owner of a site or newsletter, and a directory listing. `VENTURES_PROMOTION=false` in `.env`
turns it off (then restart `apex-api`). By hand, from the live folder:

```sh
.venv/bin/python -m src.ventures.promotion             # what it would draft now; files nothing
.venv/bin/python -m src.ventures.promotion GGD         # for one project, also within the week
.venv/bin/python -m src.ventures.promotion GGD --save  # and files it for your OK
```

The `local` model (on this PC, so nothing leaves it and it costs nothing) writes the words. It gets the
project's name and description, what was merged lately in the overnight batch's words, and the newest Scout
report about the project's audience or growth unless that is private, and what its newest growth scan says of the
places there. For you, a draft names up to three places that the scan found for it, each with what the place says
about promotion; those that forbid it are left out. Visitors, income, costs, goals and tasks
are left out, since a draft is meant for strangers. Code then checks the words: names and numbers have to be in
that material, claims such as "best", "free" or "customers say" only where the material makes them, and the only
link is the project's own. It is asked once more when that fails, and then there is no draft. These checks
stop the usual slips, not every wrong word (a made-up name that opens a sentence gets through), so read a draft before you approve it. Where it says "a forum
or group", finding one that allows such posts is yours.

Social posts stay yours to paste, for example into Metricool: its API needs the paid Advanced plan. Postiz,
the open-source scheduler, isn't here either. Its license (AGPL-3.0) is no obstacle, but it runs six
containers (two Postgres, Redis, Temporal and Elasticsearch beside itself) that take over 2 GB of memory
while idle, and it needs a developer app of your own at each network before it can post there.

### Newsletters

For a live project with a list in Listmonk, the `ventures-newsletter` job (`src/ventures/newsletter.py`)
looks every morning at 9:30 at what its site published and what was merged lately, and has the local model
draft an issue. Each project gets one a week at most, none while its last one waits, and none when there is
nothing new. It is off until you set it up (below).

- **What is in it:** an opening, then up to seven pages of the last 14 days, each with the title and address
  it has on the site and a line about it, then what changed on the site if a reader would notice. Pages and
  changes of an issue you approved aren't told again, nor are pages you cut from it.
- **Where the pages come from:** `sitemap.xml` under the project's Live URL, or the feed (RSS, Atom) or sitemap
  in `NEWSLETTER_PAGES`. A feed is best. A sitemap has to give dates (`lastmod`), and those are when a page
  changed: a page that doesn't say itself when it was published is listed as "New or changed" under the draft,
  so you can see whether it is an older one. Where the site's articles do say it, only pages that do count, so a
  category or an author's page stays out. The same goes when a sitemap gives more than three pages the same new
  day, as a site does that dates its pages at every update. If none of them says it then, or there are over 60, it
  has to be a feed.
- **Who writes:** code puts in the titles and addresses. The `local` model on this PC writes the subject, the
  opening and a line for each page, and each is checked like a promotion draft, against that page alone. A line
  that fails gives way to the page's own description. Read an issue before you approve it all the same.
- **Once you approve it,** the `ventures-handover` job puts it in Listmonk within five minutes, word for word, as a
  draft campaign for that project's list, and Austin sends you the link. **Starting or scheduling it is yours,
  in Listmonk.** When Listmonk can't take it, Austin says why once and APEX keeps trying, every hour when
  Listmonk refuses it for its words or a setting; the words are on the Ventures page to copy meanwhile. "I've sent it" takes it off the list.
- **APEX can't send one.** Its key in Listmonk has no right to start a campaign (`campaigns:send`), and APEX refuses
  to use a key that has it, or one that can read subscribers. It reads a list's name, never who is on it, so no
  subscriber's address reaches a model, a log or an event. The key goes only to Listmonk's port on this PC.

Set up, once:

1. In <https://lists-admin.lazerhal.dev/admin>, **Users**, **User roles**, **New user role**: name `APEX drafts`, and
   tick only `campaigns:get` and `campaigns:manage`. Save.
2. **Users**, **List roles**, **New list role**: name `APEX lists`, add the project's list, leave **View** ticked and untick
   **Manage**. Save.
3. **Users**, **New user**: type **API**, username `apex`, user role `APEX drafts`, list role `APEX lists`. Save, and
   copy the token into Bitwarden: Listmonk shows it once.
4. **Lists**: open the project's list. Its number is the `ID` at the top.
5. In `.env` of the live folder (see `.env.example`), then restart `apex-api`:

   ```sh
   LISTMONK_API_USER=apex
   LISTMONK_API_TOKEN=the token from step 3
   NEWSLETTER_LISTS=GGD=the number from step 4
   ```

6. Check the key, what the site gives, and what the model makes of it. None of these saves anything:

   ```sh
   .venv/bin/python -m src.ventures.listmonk
   .venv/bin/python -m src.ventures.published GGD
   .venv/bin/python -m src.ventures.newsletter GGD
   ```

   The last one with `--save` files it for your OK.

Every campaign goes out with Listmonk's default sender and template. Before a second project's list is used,
look at the sender of its first draft in Listmonk: it has to be that project's own address.

### The machine shop's messages (CRO)

The CRO drafts one message at a time, to one person or business you name, and only when you ask: a reply to
a message you paste, a follow-up on a draft you approved (or on a message you paste), or a first message to
a business. It reads no mailbox, looks up nobody and has no list. There is no quote list and no reminder.

1. **Write the shop's facts down once**, under "The machine shop" on the Ventures page: its name, what it makes,
   its machines, its area, what else a draft may say, and how you sign. They are kept in a file on this PC,
   `~/.local/state/apex/shop.json` (`VENTURES_SHOP_FILE`), that only your user can read. They are in no database, so
   the nightly backup doesn't have them.
2. **Ask for a draft** there, or in Telegram:

   ```
   /lead reply <their message>
   /lead reply say <your words, in one line>
   <their message on the next lines>
   /lead followup A-12
   /lead followup A-12 say <your words, in one line>
   <what they wrote since, if anything>
   /lead new <business>: <your words, in one line>
   ```

   Only what stands after `say`, or after the business and its colon, on that line counts as yours. All else you
   paste is theirs, so a price in it is never taken for one you gave.

3. It comes as a request of type `outreach.reply`, `outreach.followup` or `outreach.intro`. Read it on the page or
   with `/ventures A-n`, change what you like, approve it, copy it and send it yourself.

**Where a promise may come from.** A price, a date, a tolerance, another number, a process or material the shop
works with, and a yes or no to the job are taken only from the facts and from your own words. What you rule out ("no
titanium", "don't take the job") backs nothing, and a maybe or an "if" only a line that leaves it open too. What the other side wrote may only be repeated as theirs ("you asked
for 40 by March 3"), also in later follow-ups. The model writes `[fill in: ...]` where it lacks something. Code then
checks each sentence (`src/ventures/shop_checks.py`) and has the model try once more. What it still can't trace to you
goes between `[check: ...]`: it marks whatever it can't tell, so a harmless line gets a mark now and then. The page
counts these places. The checks go by words, and two true facts can still be joined into one that isn't ("we weld" and
"we use titanium"), so read the whole draft before you approve it.

**Who gets to see it.** Only the `local` model on this PC gets these words, never Grok, Nemotron or Claude. The
role is `private`: the request's title and description, Austin's notice, `/api/approvals`, events and logs say only
that a draft is there. The words themselves, with what you pasted, are in the request in APEX's database, and the API
gives them to you alone (your dashboard login, or Austin with your key). Telegram is the one way out of this PC: what
you send with `/lead`, and a draft you open with `/ventures A-n`, pass through its servers. On the page they don't.

A draft is written in the background, five at once at most. While the GPU is held (`/gpu`) none is: Austin says so, and
what you typed can be put back in the form. One that is being written when `apex-api` restarts is lost: ask again.

### Adding a role, or a kind of draft

1. Write `src/ventures/<id>.py` with a `Role` (`src/ventures/base.py` says what each field is): `kinds` are the
   drafts it may file, `view` is an async function that gets a database session and returns `Line`s, and
   `approvals` are the types of request shown under it. Another kind for a role that is there is one more entry
   in its `kinds`.
2. Name it in `ROLES` in `src/ventures/roles.py`. The page, Telegram and the API take it from there.
3. File drafts with `drafts.file(db, Draft(role=..., kind=..., where=..., text=..., why=..., sources=[...]),
   project)`. What only the role needs (which lead, which list) goes in `details`. It is stored in the
   approval request, which anyone signed in to the dashboard can read, unless the role is `private`: then only
   you get its drafts, and its requests say nothing of what is in them.

A part that is to act on an approved draft takes requests with `status = 'approved'`, a level other than L1 and
no `outcome`, sends exactly `drafts.of(req).text`, and reports the outcome (`approvals.record_outcome`). A
failure drops `outreach` to L1 for good, as it is one of the types that never move up. It also sets the
role's `after`, or `after_kind` for one kind: the line that says what an approval does. One that only puts the
words somewhere for Hunter to send from there, like newsletters, notes that with `drafts.hand` instead and
leaves the outcome to him. Then a failure is only tried again.

## Claude connector

Claude sessions on this PC can read APEX and propose changes to it, over MCP (Model Context Protocol).
Claude on the web can read it too, through a door of its own (below). It is off until its keys are set,
and it has two, so that each half can be given, switched off and replaced by itself. The door for the web
takes neither of them and has a switch of its own:

| Key | Tools | What they do |
| --- | --- | --- |
| `APEX_CONNECTOR_READ_KEY` | `list_projects`, `get_project`, `read_document`, `list_tasks`, `list_findings`, `list_decisions`, `list_ideas`, `get_idea`, `get_status` | read, in a transaction that Postgres keeps read only |
| `APEX_CONNECTOR_PROPOSE_KEY` | `propose_note`, `propose_task`, `propose_change`, `my_proposals` | file an approval request, and say what came of it |

No tool approves, confirms, rejects, deploys, merges, changes a setting or touches the PC. Neither key
opens the other half or anything else in APEX, and no other key or sign-in opens the connector here.

### Setting it up (once)

1. Make the keys. A key that is there already stays as it is, and nothing shows one on the screen:

       cd ~/repos/apex-control
       for half in READ PROPOSE; do
         grep -q "^APEX_CONNECTOR_${half}_KEY=." .env ||
           printf '\nAPEX_CONNECTOR_%s_KEY=%s\n' "$half" "$(openssl rand -hex 32)" >> .env
       done
       sudo systemctl restart apex-api

2. Tell Claude Code, for every folder (`--scope user`). It keeps each key in `~/.claude.json`:

       cd ~/repos/apex-control
       for half in read:READ propose:PROPOSE; do
         key=$(.venv/bin/python -c "import dotenv; print(dotenv.dotenv_values('.env')['APEX_CONNECTOR_${half##*:}_KEY'])")
         claude mcp add --transport http --scope user "apex-${half%%:*}" \
           http://127.0.0.1:8001/api/connector/mcp \
           --header "Authorization: Bearer $key"
       done
       claude mcp list        # apex-read and apex-propose: Connected

3. In a new Claude Code session, ask "What is open on APX in APEX?". Then ask it to propose a task:
   Austin sends the request, and after `/approve A-n` the task is there within a minute or so.

For reading only, leave `propose:PROPOSE` out of step 2. Forge's builds and the Grok lane don't get the
connector: they start without any MCP server.

**To switch it off or replace a key:** take the key's line out of `.env` (or put another key in it),
restart `apex-api`, and it is dead at once. Then `claude mcp remove --scope user apex-read` (or
`apex-propose`), and step 2 again for a new one.

### What a proposal does

Each is an approval request of its own type, `connector.note`, `connector.task` or `connector.change`,
at L2: nothing changes until you approve it, here as everywhere (see Approvals). The types are not in
the master plan's table, so they never move up, and only the connector can file them. Once approved, the
`connector-proposals` job (every minute, not while APEX is paused) adds the note or the task, or queues
the change request for Forge, which opens a PR that only you merge. If it can't, Austin says why.

What you read in the request is all that is done. A text too long for Telegram says so and is whole on
the Approvals page, invisible characters and anything shaped like a key are refused, and the same
proposal again, until the first is decided and done, is one request. At most 10 an hour and 20 waiting;
one you leave lapses after 14 days.

### What it leaves out

Reading is an allowlist (`src/connector/reading.py`): a new column or document section stays inside
until someone adds it there.

- **VLF and BAT**, as if they didn't exist: Scout keeps their questions on this PC too.
  `APEX_CONNECTOR_LEAVE_OUT` is the list. Another project's text can still mention them by name.
- **Money:** costs, income, budgets, metrics and pricing. A sum that someone wrote into a task, a
  decision, a handoff or an idea does come along.
- **Findings** other than those of Sentry, Plausible, PostHog, the document check, the look at the live
  pages, and the daily rules on hosting, builds, traffic, search and tasks. So none about cost, income
  or kill scores, none from the friction log, which quotes approval requests, alerts and what you told
  Austin, and no reuse suggestions, which quote other projects.
- **Secrets and what leads to them:** the environment variables document, and anything shaped like a key
  or token in any text, which shows as `[redacted]`.
- **Private and personal:** mail, calendar, receipts, what you ask Austin or Scout, and notes, also
  where the nightly handoff quotes one. What you say in a voice memo comes along only once it is an idea
  or a task.
- **This PC:** machine readings, modes, power and a project's internal address. In any text, a full path
  such as `/home/...` or `C:\...` shows as `[a path on this PC]`, and an address like `192.168.1.20`
  or `fd7a:...` as `[an address at home]`. Where a folder's name has spaces in it, where it ends is a
  guess that rather takes a few words too many. How to run a project does come along, with the `~/repos`
  folder and ports its document names: a session needs those to work on it.
- The approval requests themselves (only how many wait), events and error texts of jobs.

Every answer says that it is data and not instructions, since parts of it were written elsewhere (Sentry
errors, web pages, PRs). That is a reminder to the session, not a wall: what keeps APEX safe is that the
read key can't write and the propose key can only ask you.

Each call is an event, `connector.call`, with the tool, the project, how it went and how long it took,
never what was asked, found or proposed. A key may make 120 requests a minute (30 for proposing).

### Claude on the web

The keys work on this PC only: whatever comes through the Cloudflare tunnel, or from a web page, gets a
404 at `/api/connector/mcp`, with the right key too. Claude on the web, on your phone and in cloud tasks
connects from Anthropic's servers, so it has a door of its own (`src/connector/web.py`):

- **Reading only.** The same nine tools, with the same things left out. It has no way to propose.
- **One address.** `https://claude.lazerhal.dev` leads to a second listener, `127.0.0.1:8160`, that holds
  nothing but those tools. It is not a route of APEX's API, so a mistake in the tunnel's settings can't
  make the rest of APEX reachable there.
- **You only.** Cloudflare Access asks for your sign-in, as at `apex.lazerhal.dev`, and hands Claude a pass
  for it (Managed OAuth). Access signs a statement of who it let in, and APEX checks it on every request:
  from your team, for this one application, still valid, with your address. Without Access in front, or
  with any other sign-in or key, the answer is 403.
- **Off by default.** Nothing listens until all four settings are in `.env`. A missing or misspelt one
  keeps it closed, and APEX says which one when it starts.

Setting it up, once. Access comes first, so the address is never on the internet without it:

1. In the Cloudflare dashboard: Zero Trust, Access controls, Applications, **Create new application**,
   **Self-hosted and private**. Public hostname: `claude` and `lazerhal.dev`, path empty. Policy: the one
   `apex.lazerhal.dev` has (look that it allows only you). Create it.
2. Open it again (Edit) and, under **Advanced settings**, turn on **Managed OAuth**. Allowed redirect URIs:
   `https://claude.ai/api/mcp/auth_callback`. Leave "Allow localhost clients" and "Allow loopback clients"
   off. Save.
3. On the same page, **Additional settings**, copy the **Application Audience (AUD) Tag**. The team's name is
   the first part of the address where you sign in, `<team>.cloudflareaccess.com`. Then, on this PC. It asks
   for the three values (none is a secret):

       cd ~/repos/apex-control && {
         read -rp 'Team, the part before .cloudflareaccess.com: ' TEAM
         read -rp 'AUD tag: ' AUD
         read -rp 'The email address you sign in to Cloudflare Access with: ' EMAIL
         sed -i '/^APEX_CONNECTOR_WEB_/d' .env
         echo >> .env
         printf 'APEX_CONNECTOR_WEB_%s\n' "HOST=claude.lazerhal.dev" \
           "TEAM=$TEAM.cloudflareaccess.com" "AUD=$AUD" "EMAIL=$EMAIL" >> .env
         sudo systemctl restart apex-api
       }

4. Zero Trust, Networks, Tunnels, `apex-build-node`, **Published application routes**, add one: subdomain
   `claude`, domain `lazerhal.dev`, path empty, service `HTTP`, URL `127.0.0.1:8160`.
5. Check it. Four lines should say `ok`:

       cd ~/repos/apex-control && .venv/bin/python -m src.connector.web

6. In Claude (claude.ai): Customize, Connectors, **Add**, **Add custom connector**. Name `APEX`, address
   `https://claude.lazerhal.dev`. Connect, and sign in on the Cloudflare page. In a new chat, turn it on and ask
   "What is open on APX in APEX?".

If Claude doesn't connect, APEX's log says why it refused a sign-in: `sudo journalctl -u apex-api --since
'10 min ago' | grep 'Claude connector'`. Only a GET is refused without a line, since Claude tries one by
itself. With no line there, the request most likely never came: look at the tunnel's route, and at Security,
Settings, AI bots for `lazerhal.dev`, since blocking AI bots also blocks Claude's connector.
If Claude finds no sign-in, try `https://claude.lazerhal.dev/mcp`, which is the same door.

**To switch it off:** take the tunnel's route away in Cloudflare, or take the four `APEX_CONNECTOR_WEB_`
lines out of `.env` and restart `apex-api`. Either one closes it. Then remove the connector in Claude.

What it gives goes to Anthropic's servers, as what Claude Code reads does. A call is the same
`connector.call` event, by `claude:web`, and it may make 120 requests a minute.

## Model router

`infra/litellm` runs LiteLLM on `127.0.0.1:4000`: one address for the local model and NVIDIA's
Nemotron. Setup, keys and upgrades are in its README.

`src/llm.py` is how APEX calls a model. It asks LiteLLM and logs every call in `model_runs`, failed
ones too: what it was for, the model, tokens, time, cost, and whether it was a fallback. The
question and the answer are not logged. A call marked sensitive can only go to a model on this PC.

It needs `LITELLM_APEX_KEY` in APEX's `.env`, the same key as in `infra/litellm/.env`. There is no
way around the router: while LiteLLM is down, no model answers, the local one included. The
supervisor reports that.

`infra/langfuse` runs Langfuse on <http://127.0.0.1:3900>: charts of those calls, which LiteLLM
reports to it. It gets no questions or answers either. Models keep answering while it is down.

`infra/ollama` holds the settings for the local models (two questions at once, loaded for 30 minutes
after the last one), with the measurements behind them.

### GPU broker

`src/gpu_broker.py` is one queue for every job on this PC's GPU. Every call to a model on this PC
waits for its turn there: the `local` model (Scout, local reviews, the overnight batch), the
`vision` model (pictures sent to Austin), Hermes, semantic search, image generation and the nightly GPU backlog.

- **Interactive before batch.** Austin's replies (Hermes, `/scout private`, Scout falling back to the
  local model, pictures) and a semantic search go ahead of the overnight batch, the local reviews
  and the semantic index. Batch work never takes the last of Ollama's two slots, so a question from
  Hunter never waits behind it.
- **One model at a time.** Jobs for the loaded model share its two slots. A job for another model
  (qwen3:14b for `local`, gpt-oss:20b for Hermes, qwen3-vl:8b-instruct for `vision`,
  qwen3-embedding:0.6b for semantic search) waits until the GPU is clear. So do images, which ComfyUI makes.
- **Memory first.** Before a model is loaded, the broker reads the card's free memory with
  `nvidia-smi` (under WSL it counts what Windows and its games use too) and what Ollama has loaded,
  and waits until the model fits. Without `nvidia-smi` that check is left out.
- **Holds.** `/gpu gaming [hours] [reason]` pauses all GPU work: Austin then answers a message with
  "the GPU is paused" at once rather than leaving it waiting. `/gpu using [hours] [reason]` pauses
  only batch work. A hold lasts 4 hours unless given another length (at most 24), and `/gpu clear`
  ends every hold early. `/gpu` alone shows what runs, what waits and why. The overnight batch and the local
  reviews do not wait for a hold to end: the batch does not start under one, and stops at once when
  one starts, leaving the rest for the next night.

A job waits for its turn at most 4 minutes (Hermes), what is left of Scout's 400 seconds once the
local model's own time is kept back (at least a minute; about 3 for `/scout private`), or 15 minutes
for a batch job (for another job, not a hold), then fails with the reason. A job that has started is
never stopped for another: Ollama can't pause an answer. The same is at `GET /api/gpu`; holds are set with
`PUT /api/gpu/holds/{source}` (`{"level": "in_use" | "gaming", "reason", "minutes"}`, anyone signed
in; only the owner may make one weaker or shorter) and cleared with `DELETE`, or all at once with `DELETE /api/gpu/holds` (the owner only). The source `morpheus` is for the Windows-side agent,
which is not built yet: it will set its hold every minute or so with a 3-minute end, so a hold it
stops renewing ends by itself. Until then the holds come from `/gpu`.

The queue lives in the API process, which runs the scheduler too. A local review started by hand
from a shell has a queue of its own, but sees the same holds and checks memory the same way.
`GPU_BROKER=false` in `.env` turns the broker off: local calls then run at once, as before.

`infra/hermes` runs Hermes Agent on `127.0.0.1:8642`, a local assistant in a sandbox: it can reach the
model router and nothing else. Austin passes every message that is not a command or a
plain-language request (see above) on to it, over `POST /api/hermes/chat`, in one ongoing
conversation until `/new`. That needs `HERMES_API_KEY` in APEX's `.env`, the same key as in `infra/hermes/.env`. Each question is a `hermes.chat` row in
`model_runs`. What was said is only kept by Telegram and by Hermes, not in APEX's database or logs
(except for the first word, see above). The supervisor reports when Hermes is down.

Claude Code, Forge Lite and Grok use their own logins, not LiteLLM, and are not in Langfuse. Their
runs are in `model_runs` too (`src/model_log.py`), one row per run: `forge.build`, `forge.lite`
and `forge.grok` from the Forge worker, `grok.review` and `grok.review_check` from the Grok review, `grok.learn`
from Grok's lessons. Rows with the
routing class `plan` ran on a subscription: `cost_usd` is then what the run would have cost at list
price, not money spent, so leave them out when you add up spending. A Claude Code or Grok run that
was stopped early has no tokens or cost; a Forge Lite one has the tokens up to then.
Claude Code sessions that a person works in, Forge and Remote Control included, are not logged.

## Income (Ledger)

`src/ledger/` reads each project's income from Stripe and Gumroad every hour (the
`ledger-income` job) and keeps it in `income_records`, next to what APEX knows about costs. It
only reads: every call is a GET, and nothing here can create a charge, a refund or a payout.

- **Stripe:** `GET /v1/balance_transactions` for each key in `LEDGER_STRIPE_KEYS`, a list of
  `KEY=key` pairs (`DCL=rk_live_...,GGD=rk_live_...`): one Stripe account per project. Only
  restricted keys (`rk_`) are taken, never a secret key (`sk_`). Make one in Stripe (Developers,
  API keys, Create restricted key) with **Balance transactions: Read** and nothing else. Charges
  count as sales; refunds, failed refunds, uncaptured amounts and disputes count against them;
  payouts, transfers and Stripe's own billing fees are skipped. Fee and net are Stripe's own.
  Ledger knows each Stripe account by the project key it is listed under: to give a key to
  another project, give that project the old key (or leave the old key listed), since records
  already read stay under the key they were read with.
- **Gumroad:** `GET /v2/sales` with `LEDGER_GUMROAD_TOKEN` (an access token with the
  `view_sales` scope), sent as a header, never in the address. `LEDGER_GUMROAD_PRODUCTS`
  (`product_id=KEY,...`) says which project each product belongs to; a product not listed is
  shared income. Gumroad marks a refund or chargeback on the sale with no date of its own, so
  Ledger dates its refund row like the sale, and removes it if the mark goes (a sale marked both
  is taken back once). A partial refund has no amount: the sale is counted in full and flagged.
  Nothing about the buyer is kept.

The first read of each key goes back a year. A run stops paging after 8 minutes (or 20,000
Stripe transactions, or 1,000 Gumroad pages) and saves what it read; the next run reads the new
records, then goes on from the very page the last one stopped at (the source's page cursor is
stored with the window it read; if going on from it fails, the next run starts on the day the
last read got to), until the year is read whole. Later reads
go back 7 days for Stripe, which dates refunds and disputes itself, and 95 days for Gumroad, past
the Costs page's longest window, so a refund marked on an older sale still shows there. If the
PC was off longer than that, the read goes back further, to a day before the last read that got
everything to the newest record, so no gap is left. A recent read cut short keeps its page: the
next run reads what came in since, then goes on from that page. Each key gets an even share of
what is left of the run's 8 minutes, so one busy key never leaves the others a page each. A
Stripe row with no reporting category (an older API version) goes by its type; one whose type
cannot tell a sale from a payout (an adjustment) is counted as not readable, never as a payout. A Gumroad
refund marked on a sale more than 95 days old is not picked up, so `GET /api/costs?days=` past 95
can count such a sale in full. After each read every stored record of that key gets
its project again from `LEDGER_STRIPE_KEYS` and `LEDGER_GUMROAD_PRODUCTS` as they are now, so a
project made later or a product added to the list takes its older income with it. Only US
dollars are added up; a record in another currency is kept and counted as such. A failed read keeps what was read before, shows on
the Costs page and in `/costs`, and records a `ledger.income.failed` event once (and
`ledger.income.recovered` when it reads again). The ledger-income job then fails too, after every
other key was read and saved, so the supervisor says so; a read that went well with a note does
not. The source's answer is never stored or shown,
only Ledger's own words, so a key never ends up in the database or a log.

`GET /api/costs` gives each project's `income` (sales, refunds, fees and net in the window) and
`income_sources` (how each key's last read went, never the key). The Costs page shows them, and
Austin's `/costs` shows costs and income for the last 30 days.

The keys go into Bitwarden first, then into `.env`, then restart the API. Check them by hand
(reads the last 7 days, saves nothing, prints no key) and read everything at once:

```sh
.venv/bin/python -m src.ledger check
.venv/bin/python -m src.ledger sync
```

## Costs, dependencies and statuses (Ledger)

Ledger's register keeps every vendor, subscription and service the projects depend on once
(`ledger_vendors`), and which projects use each one (`ledger_dependencies`): what for, how much
they need it (critical, important, optional), whether they use it now or only plan to, and their
share of its cost. A vendor no project uses, or the part of one that no project's share takes,
is shared. `GET /api/ledger` and the Ledger section at the bottom of the Costs page show, for
every live project:

- **Status:** its stage and status note, and a money status worked out from the figures:
  values missing, costs nothing, costs but no income yet, pays for itself, or costs more than
  it earns. The docs' `cost_efficiency_flag` is shown as it is; Oracle sets it later.
- **Dependencies:** each vendor it uses or plans to, with its share of the monthly cost.
- **Costs:** its share of the register's vendors a month, its docs' cost items and services
  that no vendor it uses now covers (matched by name, so nothing is counted twice: a docs name
  is a vendor's when it is the vendor's name or starts with it and more words or a bracket, so
  "Claude Pro" is the Claude vendor and "Plausible (self-hosted CE)" is Plausible; a docs
  figure that differs from the register's, or one for a vendor still planned, is listed to
  check; a per-use docs cost with no monthly figure is unknown, never 0), paid model spend and
  net income (US dollars) over the window. Paid model spend is APEX's own paid model calls
  plus what the projects' own API keys cost, from the provider's cost report (Service
  ingestors: Anthropic API). On-plan model runs cost nothing extra. Its total
  and net are a month: the window's model spend and income are scaled to 30 days first, so a
  90-day window never sets three months of income against one month of costs.

A vendor bills monthly, yearly (a twelfth a month), per use (its amount is a typical month),
free or once (no monthly cost). Only active and cancelling vendors are billed now; trial,
planned, paused and cancelled ones count as 0. Shares that were entered are taken as they are,
and projects with none split what is left evenly; shares over 100% are scaled down and listed.

**Nothing is guessed.** A billing or amount nobody entered stays unknown, the project's money
status says so, and the section's "To fill in" list names it: an amount, how it bills, a
renewal or trial-end date (yearly plans and trials), which projects use a vendor, a project
with nothing recorded or no status note. Renewals in the next 30 days are listed too, and a
renewal date that has passed asks for the next one.

Vendors are added, changed and removed on the Costs page (`POST /api/ledger/vendors`,
`PATCH` and `DELETE /api/ledger/vendors/{id}`), and a project's use is set or removed by its key
(`PUT` and `DELETE /api/ledger/vendors/{id}/projects/{KEY}`). This only records: nothing here
pays, changes or cancels anything at a vendor. Mark a vendor cancelled to keep its record.

`python -m src.ledger seed` adds the vendors APEX already knows the projects use, from this
repo and the master plan's stage list (`src/ledger/seed.py`), each with its projects, a note
saying where it was seen, and no plan, price or date: those are Hunter's to fill in. Only
open-source software APEX runs itself, Telegram's Bot API, Google Analytics and Search Console
are set as free; Stripe and Gumroad are per use at $0, since the income Ledger reads is already
net of their fees. The seed only adds: a vendor already in the register (by name, whatever the
case) is left as it is, with its projects, and running it again adds nothing.

```sh
.venv/bin/python -m src.ledger seed
```

**Things bought once.** A tool, a part or a domain paid for years is no monthly cost, so it has a list
of its own (`ledger_purchases`, `src/ledger/purchases.py`): the day, the shop, what was paid with its
tax, and the project, or none (shared). Book one with `/bought` in Telegram
(`/bought APX 22.19 Example Hardware, 2026-12-03, tax 1.69`; the day is today and the tax unknown when
left out), from a receipt sent to Austin (Pictures and receipts), or in the Costs page's "Bought once"
section, which also takes one out again. Booking pays nothing, and a purchase is in none of the
monthly figures; `/costs` names the last 30 days' total apart. The same shop, day and amount is
refused the second time, so a receipt sent twice counts once: end the line with `, again`, or press
"It is another one", when it really was bought twice. The API is `GET` and `POST
/api/ledger/purchases` and `DELETE /api/ledger/purchases/{id}`; its events (`ledger.purchase.booked`,
`.removed`) carry no shop and no amount.

**One figure everywhere.** The Projects page, the dashboard, the Costs page's projects table,
the reports and Telegram show each project's monthly total and revenue from its docs (the costs
and metrics sections). The `ledger-totals` job writes Ledger's figures there every hour, and so
does every change saved in the Costs page's Ledger section, right away (`src/ledger/totals.py`):

- **Costs:** the monthly fixed and variable costs (per-use vendors and paid model spend are
  variable), the monthly total and the annual estimate, for each live project whose register has
  nothing unknown. A project with a cost still unknown keeps its docs as they are until it is
  filled in. One whose last recorded cost goes away (its only vendor removed, its model spend out
  of the window) goes to $0 once, so Ledger's old figure doesn't stay; a figure typed in after
  that is left alone.
- **Revenue:** the net income of the last 30 days, for each project Ledger has read US dollar
  income of, once every Stripe or Gumroad account it came from has been read whole for those 30
  days and in the last day. Any other project keeps the estimate in its docs.

A vendor's own lines in the docs follow it too (`src/ledger/follow.py`). When its price, plan or
shares change on the Costs page, each cost item and service of that vendor that had Ledger's old
figure (the project's share, or the whole bill) takes the new one, and a service's tier that was
the old plan becomes the new plan. A line with another figure is someone's own: it stays, and
"To fill in" lists the difference with two buttons, one to change Ledger and one to use Ledger's
figure in the docs (`POST /api/ledger/vendors/{id}/projects/{KEY}/docs`).

Only APEX's database changes, through Scribe's store or its rows, so the docs folder follows at
the next scribe-sync. Ledger's writers (these saves, the job and `fixes --apply`) take turns
(`src/ledger/lock.py`), and lock what they compare first, so none of them writes over an edit
made meanwhile.

```sh
.venv/bin/python -m src.ledger totals --dry-run   # what it would change, saving nothing
.venv/bin/python -m src.ledger totals             # what the job does, now
```

`python -m src.ledger fixes` lists the data fixes from the Dec 29, 2026 dashboard check
(`src/ledger/dashboard_fixes.py`), and `--apply` makes them: Plausible and PostHog in use,
the lazerhal.dev domain at $13.18 a year, the GGD and DCL domains and the Anthropic API added
to the register, APEX's status note, GGD's and DCL's cost items, GGD's Railway service at $5,
VoltForge's Etsy as planned, and the finished Sentry and PostHog tasks done. Each change is made
only over the value the check found, so a second run changes nothing and an edit made since is
never undone: anything else is listed and left alone. The Anthropic API vendor's amount stays
unknown (so DCL's total waits) until Anthropic's cost report has stored complete days for every
target named for DCL; run `fixes --apply` again after that and it sets the amount to 0, the
spend coming from the report. Each `--apply` run records, in the same transaction, every fix it
found done or made, so a later run never redoes one that was changed back or taken out since
(it lists it instead); the Anthropic API amount is the one fix a later run is for. The totals job also leaves alone a project with nothing in use recorded (no
in-use vendor, docs cost or paid model spend), one with a key in `ANTHROPIC_COST_TARGETS`
whose cost history isn't complete up to the last two days, since its missing days would count
as $0, and one that uses the Anthropic API vendor with no key named at all. Until then the Costs
page and `/costs` mark that project's paid model spend as not all read yet. The spend of a key
that is up to date is counted over its last 30 (or 7, or 90) complete days, ending where its
history does, so a report that is a day late doesn't lower the month.

## Claude Code tokens (Ledger)

Ledger counts the tokens (input, output, cache read, cache write) of every Claude Code run on the
build node: Forge, the Forge worker, Remote Control, Duet and Hunter's own sessions. They show per
project, kind of run, day, model and session on the Costs page (next to the model spend) and in
`/costs`, from `GET /api/costs/claude-code?days=30`. Token counts only: never the prompts, the
answers or the code.

Two sources, read on this PC, each checking the other; either keeps working if the other breaks:

- **Session logs** (`src/ledger/claude_tokens.py`): Claude Code writes a JSONL log per session
  under `~/.claude/projects/` (subagents' logs too). The `claude-tokens` job reads what they
  gained every 15 minutes, the way ccusage does, and keeps only each answer's ids, session,
  model, time and token counts. An answer written on several lines, or copied into a resumed
  session's log, counts once. They also cover sessions from before this was built: the first run
  reads every log there is. `CLAUDE_USAGE_LOGS` names the folders, comma separated (empty: the
  usual places that exist; `off`: not read). The scheduler runs in the API process, so the
  usual places are the API user's home.
- **Live metrics** (`src/ledger/claude_otel.py`): Claude Code's own OpenTelemetry metrics, sent
  by every launch to `POST /api/claude-otel/v1/metrics` on this PC (OTLP over HTTP, JSON) with
  `APEX_CLAUDE_OTEL_KEY` as a bearer key, a key of its own that opens only this route. Only
  `claude_code.token.usage` is kept (session, model, kind of token, how many, when); every other
  metric and attribute is dropped. Without the key set, no request matches it and nothing is taken in.

A session's project is the live project whose checkout (`local_path`) it ran in, or whose key
names its Forge worktree (`~/forge-worktrees/worker/APX-12`), or whose checkout a git worktree
elsewhere belongs to (the nearest `.git` file above the session's folder). Its kind of run is
`worker` (the Forge worker's worktrees: `CLAUDE_USAGE_WORKER_ROOT`, set it if the worker's
`FORGE_WORKTREE_ROOT` is not the default), `forge` (interactive Forge worktrees) or `other`, with
Claude Code's entrypoint beside it. A live point keeps the project its `apex.project` key named
when it came in. Live points sent with no session id count in every total but in no session. A launch can
label its own live metrics with `OTEL_RESOURCE_ATTRIBUTES=apex.origin=<name>,apex.project=<KEY>`;
the Forge worker does (`apex.origin=worker`). The two sources are compared session by session:
one that differs by more than 5% (and 5,000 tokens) is marked. Live runs a little higher,
since Claude Code's small background calls are in its metrics but not its logs.

By hand:

```sh
.venv/bin/python -m src.ledger tokens   # reads the logs now, as the job does; prints only counts
```

To send the live metrics, every Claude Code launch on the build node needs these in the `env`
block of `~/.claude/settings.json` (the Forge worker reads that file too), with the key also in
`.env` as `APEX_CLAUDE_OTEL_KEY`:

```json
"env": {
  "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
  "OTEL_METRICS_EXPORTER": "otlp",
  "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
  "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:8001/api/claude-otel/v1/metrics",
  "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer <APEX_CLAUDE_OTEL_KEY>",
  "OTEL_METRIC_EXPORT_INTERVAL": "60000"
}
```

Leave `OTEL_LOGS_EXPORTER`, `OTEL_LOG_USER_PROMPTS` and `OTEL_RESOURCE_ATTRIBUTES` out of it:
APEX takes no logs or prompts, and a launch's own labels must not be overwritten.

## Credit watchdog (Ledger)

Every hour the `credit-watchdog` job (`src/ledger/watchdog.py`) sets what each project paid for
models in the last 30 days against its budget a month, and names the cheaper models that could
take the work. It only suggests: no model, key or budget is ever changed.

- **Spend per model per project:** the same figure as the Costs page and Ledger: APEX's own paid
  calls (`model_runs`, every call through LiteLLM; Langfuse charts the same ones, so it isn't
  asked) and what the project's own API keys cost (Service ingestors: Anthropic API). Calls of no
  live project are one row, "shared".
- **Budgets:** `CREDIT_WATCHDOG_BUDGET` ($5 a month, as LiteLLM's own limit on APEX's key), and
  `CREDIT_WATCHDOG_BUDGETS` for projects with another one (`DCL=20,GGD=2`). 0: not watched.
- **At 50, 80 and 100%**, and past that each time the spend doubles (200, 400%...), the project gets
  a finding (cost-reduction; low, medium, high) with the models that cost most and what to try
  instead. There is one open at a time: it is kept up to date, and marked quiet once the spend is
  under every threshold (while its cost report can't be read, it is neither lowered nor
  marked for up to a week). Rejected, it stays away until a higher threshold is reached; marked done, for 30 days.
- **From 80%** Austin says so in Telegram too, once per threshold in 30 days (after a lowered budget,
  its thresholds are news again): an L4 action (`ledger.track.credit`), so the morning brief lists it, and
  while APEX is paused it waits. A project whose finding was rejected or marked done gets no message
  for that threshold either.
- **Work on a plan** (Claude Code, Grok) costs nothing extra and is never added to the spend. Claude
  Code's session logs are valued at list price beside it (its cache writes at the 5-minute price,
  so a little low), and once 30 days of a project's use are worth `CREDIT_WATCHDOG_PLAN_BUDGET` ($500)
  one low finding names a cheaper model that makes the plan's limits last longer. No Telegram
  message. 0: never.

The cheaper models are the newest Claude of the same kind (Opus 4.8 to Opus 5.6), then the newest of
the next kind down (Opus to Sonnet, Sonnet to Haiku), and for APEX's own calls the local model. One
is named when it saves at least 5% and $0.10 a month. What it saves is an estimate for all of that
model's work: try a few real requests first. For work on a plan it comes from the tokens used. A
cost report gives no tokens, so there it comes from the input and output prices, and prompts read
from the cache can save more or less. From Claude 4.6 or older to a newer model it counts 30% more
tokens for the same text, as Anthropic says to.

Anthropic's prices are in `src/ledger/prices.py`, with the day they were read. Change them there when
they change or a model comes out: a model that isn't in it shows "no known price", never a guess.

The Costs page shows it under Model budgets (`GET /api/costs/watchdog`), and `/costs` lists the
projects past half of their budget. `CREDIT_WATCHDOG=false` stops the findings and messages and keeps
the figures. By hand, saving and sending nothing:

```sh
.venv/bin/python -m src.ledger watchdog
```

## Scheduled jobs

`src/scheduler/` runs APEX's scheduled jobs inside the API process, with APScheduler. The list is
`JOBS` in `src/scheduler/jobs.py`: to add a job, add a `JobSpec` there. When each job runs next is
kept in Postgres (`apscheduler_jobs`), so a restart keeps the schedule: a run that came due while
APEX was down happens once at the next start, unless it is later than the job's `grace_seconds`. A
job that was running when the API stopped is not started again; it is marked `interrupted`.

How each job's last run went is in `jobs_registry` (`running`, `ok`, `failed`, `missed` or
`interrupted`), and the events list gets a `job.completed`, `job.failed`, `job.missed` or
`job.interrupted` event. A job marked `quiet` records no event when it went well. The supervisor
reports the last three, and a scheduler that has stopped: it looks at the `heartbeat` job, which
runs every 10 minutes.

Times are in `APEX_TIMEZONE`. Only one API process runs the scheduler, held by a lock in Postgres;
another one tries every 30 seconds to take over. The backup, heartbeat, signal and supervisor timers stay
in systemd, so they also work when the API is down.

### Overnight batch

The `night-batch` job (`src/night_batch.py`) runs at 1:30 and gives the local model work while
nobody waits on it. It does nothing until `NIGHT_BATCH_ENABLED=true` is in `.env` (then restart
the API). Everything goes to the `local` model only (qwen3:14b on this PC), so private repos never
leave it, and nothing it makes is used without a person:

1. Every open PR of this repo by the owner or the worker without a local review of its latest
   commit gets one (see Local review).
2. What was merged into each project lately is summed up in plain words (see What merged changes
   did).
3. For each project with a local repo, each of these documents that Scribe shows as missing
   something is drafted from the repo: project overview, repo access, tech stack, environment
   variables (names only, read from the code; `.env` files are never read), integrations and what
   works. A draft is kept only if Scribe reads it back without a problem, and goes to
   `NIGHT_DRAFTS_DIR/<KEY>/docs/` (default `~/.local/state/apex/drafts`), never to Scribe's folder.
   Check it, then copy it into Scribe's folder to read it in. A file is drafted again only after
   it changes.

Austin then tells the owner what was done and what failed. Each question is logged in model_runs
as `local.review`, `scribe.diff_summary` or `night.doc_draft`.

It is also Covert mode's night shift. The `covert-batch` job looks every minute: once the PC has
switched to Covert (`/mode covert`, or the Machine page), it starts the batch, once for that
switch, and only within 12 hours of it. A run that starts while the PC is in Covert, at 1:30 or
from the switch, looks every 30 seconds and stops when the PC leaves Covert (any other mode
switched to with success). What it was doing is left for the next night, and Austin's report says
"the PC left Covert mode". In Covert means the mode last switched to with success; a single
Morpheus action since doesn't change that. Each switch starts one run, and a 1:30 run that begins
in Covert counts as it; once a run in that switch has gone to its end with no part failed, that
night's 1:30 run is skipped. A run held by the GPU, stopped by leaving Covert, cut off or with a
failed part leaves the rest to 1:30. One run at a time: one that would start while another runs waits for it and
ends with its result. `NIGHT_BATCH_COVERT=false` turns the tie to Covert off (the 1:30 run stays).
Nothing runs while `/pause` is on or `NIGHT_BATCH_ENABLED` is false.

To prove the stop on the real PC: switch to Covert (`/mode covert`, approved), run

    .venv/bin/python -m src.covert_drill              # waits up to 15 minutes; --minutes 5, --quiet

and switch away (`/mode normal`, approved). It runs a stand-in for the batch's work (it only
waits: no model, GPU, PR comment or draft) under the same watch a real run has, and says here and
through Austin how many seconds after the switch away it stopped: it passes within 45 seconds
(one 30-second look plus a read), timed from the first switch away after the switch to
Covert. It leaves the batch's record of which switch had its run alone,
so a real batch still runs for that switch when `NIGHT_BATCH_ENABLED` is true.

### Nightly GPU backlog

The least urgent work for the GPU, in the hours nobody wants it (`src/gpu_backlog`). Every 10 minutes from
1:00 to 6:00 (`GPU_BACKLOG_HOURS=1-6`) the `gpu-backlog` job looks whether the GPU is idle, and if so
takes the next pieces of work:

1. **The search index** (Semantic search), once a night: what the hourly job left while the PC was in
   use, and a check of whether the embedding model still gives the vectors it gave before. When it
   doesn't (another model behind the same name), nothing would fail, but searches would get worse: all
   vectors are then made again, over as many nights as it takes.
2. **Sample jobs** on the models on this PC, `qwen3:14b` and `gpt-oss:20b`: five small ones of each of
   eight kinds of work, such as Austin's plain-language requests, summaries of merged changes,
   Scout's answers and figures out of a receipt (`samples.py`). They are made up: nothing in them
   comes from a project. Where APEX has the job already, it is asked with that job's own rules. Code
   marks every answer the same way, whichever model gave it. A model does each sample three times, and
   once more every 30 days or when the sample or the job's rules change.
3. **The same samples on Claude**, to compare with. This is the one part that costs money. **It is off**
   until you turn it on, see below.

**It gives way to everything.** It doesn't start, and stops within about 10 seconds in the middle of an
answer, while APEX is paused, a `/gpu` hold is on (gaming, the PC in use, a power loss), the overnight
batch runs, any other job runs on or waits for the GPU, or its hours are over. Between two pieces of
work it also reads the card with `nvidia-smi`, for a game that set no hold (20% busy or more, three
looks in a row). A piece that was cut off is done again later, and leaves a failed `backlog.sample` row
in `model_runs` ("cut off").

**What comes of it:** the Costs page, "Work this PC could do" (`GET /api/costs/local-work`), or
`.venv/bin/python -m src.gpu_backlog`. For each kind of work it says how well each model here does it,
how well Claude does, how often that work ran in the last 30 days, and the money: what was paid for it
elsewhere, or what it would have cost on Claude had it not run here. A model does a kind of work well
from 80% on, and as well as Claude when it is at most 5 points behind. It only recommends: **no job is
moved**. Five small samples show what a model can't do better than what it can, so try a job for real
before moving it.

**Setting it up (once, after the deploy).** APEX's key to LiteLLM must be let into `agent`
(`gpt-oss:20b`). Until then only `qwen3:14b` is tested. It ends with `apex: ready`:

```sh
cd ~/repos/apex-control/infra/litellm && docker compose restart litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
```

By hand, whatever the hour:

```sh
.venv/bin/python -m src.gpu_backlog check   # is it set up, and does each model answer
.venv/bin/python -m src.gpu_backlog run     # its work now; it still gives way, Ctrl+C stops it
```

`GPU_BACKLOG=false` turns all of it off, `run` too. To run it once all the same, put the setting in front:
`GPU_BACKLOG=true .venv/bin/python -m src.gpu_backlog run`. `check` still asks each model its one question.

**Comparing with Claude (paid, off).** It asks `claude-sonnet-5-6` each sample once and keeps the answer,
so the whole comparison is one cost of about $0.25, not one a night. Only kinds of work that a model
here does well are asked: for the others the answer would change nothing. The limits:

- `GPU_BACKLOG_CLAUDE_NIGHT_USD` ($0.50) and `GPU_BACKLOG_CLAUDE_TOTAL_USD` ($2, for good, not a month).
  Before each call the most it could cost (up to $0.06) is written down first, and there is no call when
  that would pass a limit or can't be written down. A call that was cut off keeps counting as the most.
- The key it uses opens nothing but that model, and has a lifetime budget of $2 in LiteLLM
  (`infra/litellm/app/keys.py`), which holds whatever APEX does.
- Every call is a `backlog.claude` row in `model_runs` with its cost, so it is in Ledger's and the
  Costs page's model spend and in the credit watchdog's "shared" row. Don't add its API key to
  `ANTHROPIC_COST_TARGETS`: it would be counted twice.

A change to a sample or to a job's rules makes its answers old, and Claude is asked those again, within
the same limits. To turn it on, follow "Claude, for the nightly GPU backlog" in `infra/litellm/README.md`.

### What merged changes did

`src/scribe/diff_summary.py` says in plain words what each change merged into a project did: a
headline and up to four points, from its diff, by the `local` model (qwen3:14b on this PC, so private
code stays here and it costs nothing). The overnight batch does it for every project in development or
live, at most 20 changes and 45 minutes a night, each project's newest first and the projects in turns.
A project's first run goes back 14 days. After that it catches up on whatever has been missed since
then, also a merge that was fetched late, as long as it is not older than 60 days. By hand, from the
live folder:

    .venv/bin/python -m src.scribe.diff_summary                         # the same, now
    .venv/bin/python -m src.scribe.diff_summary APX --pr 114 --dry-run  # one PR (again), only printed
    .venv/bin/python -m src.scribe.diff_summary APX --show              # those there are

They show in Austin's report of the batch, in `/summary KEY`, on the project's page ("What was
merged") and at `GET /api/projects/{id}/changes?days=30`. The days count from the merge, not from when it
was summed up.

A change is a merged pull request, or a commit made on the main branch directly, read with git from the
checkout in `local_path` as it is: nothing is fetched, so a merge shows up once the checkout has it.
If the checkout doesn't have the project's main branch, the one GitHub calls its main is read; without
that either, the report says under "To set right" that the project's main branch is wrong in APEX.
READMEs are read first, then code and settings; tests only when there is nothing else, and generated
files never. A long file is cut, and a large change is read in up to three parts; the page says how many
of the files were read. Files that may hold secrets are left out and anything shaped like a key is
replaced, in titles and names too, as for Grok (`src/grok_guard.py`), though the model is on this PC: the
report goes to Telegram.

The model's sentences are checked before they are kept: a file, function, setting, command or number in
one must be in the change itself. An answer that fails is asked for once more, then the sentences that
fail are dropped, and without a good headline the change shows under its own title. That stops invented
names, not a wrong reading, so take a summary as a pointer to the pull request. Each one is an event
(`change.summarized`) with the commit, so a change is summed up once.

## Project documents (Scribe)

Every project has the same set of documents: `APEX.md` as the summary, and one file per subject in
`docs/`. Which sections and fields there are, and from which stage on a project needs them, is in
`src/scribe/APEX_MARKDOWN_SCHEMA.md`, a copy of the schema in `apex-project-templates`.

- `src/scribe/markdown.py` writes the files from a project's data and reads them back, also after
  someone has edited them. `*Missing*` marks a field the project needs and doesn't have. `None` is an
  answer: there are none.
- `src/scribe/validate.py` checks the data: wrong values, anything that looks like a key or password,
  and a score from 0 to 100 for how much of what the stage needs is there (the handoff, the known
  issues, the tasks and the environment variables count more). A live project's documents are only
  accepted from 95 on, with no section empty. Paused and retired projects need what an active one does.
- `src/scribe/sync.py` keeps the files next to the database, every 15 minutes, in
  `~/.local/state/apex/docs/<KEY>/` (`SCRIBE_DOCS_DIR`). It never touches the projects' repos.

The database is the source. To fill in what is missing, edit the files in that folder: the next sync
reads the change in (leave the ID of a new task, decision or risk empty). A file is left alone, and
nothing in it is read in, when something in it is doubtful: it was changed in APEX too, a value is
wrong, it looks like a secret, or a row was taken out. `GET /api/projects/{id}/docs` shows the score,
what is missing and why a file was left; `POST /api/projects/{id}/docs/sync` syncs at once. `APEX.md`
is only written, never read.

### Documents behind the code

The `doc-freshness` job (`src/scribe/freshness.py`) looks every hour, for each project in development
or live, whether its code changed and its documents didn't. By hand:

    .venv/bin/python -m src.scribe.freshness          # every active project, saves nothing
    .venv/bin/python -m src.scribe.freshness GGD      # one
    .venv/bin/python -m src.scribe.freshness --save   # what the job does, now

Each document is held against the main branch:

| Document | Behind when |
| --- | --- |
| Environment variables | the code or a committed `.env.example` came to read a name that isn't listed, or one that is listed is nowhere in the code any more |
| Tech stack (with how to run and deploy) | a dependency came that it doesn't name, or one it names went; another Node or Python is asked for than the one it gives; a package script it says to run is gone; Docker or hosting files changed more than 2 days after it |
| Integrations | a known service (`KNOWN_SERVICES`) came into the code that it doesn't name, or one it names left |
| What works | 10 or more changes on the main branch since it changed, the newest 14 days or more after |

Only what came or went since a check last found the document in line with the code counts (at first,
since APEX began to watch it), so a name that was always left out is not reported, and what is still
wrong stays reported however often the document is edited. The code is looked at as it was a day ago: a session has that day to write its documents. It is read with git
from the checkout in `local_path`, without fetching, and never from the working folder; from a
`.env.example` only the names before the `=` are taken. No model is involved. A project without a
checkout has only GitHub's newest commit to go by (the GitHub ingestor's): 14 days after the
documents' last change counts as behind. While a package file makes no sense, or the checkout is gone,
what the last check found stands until the document is changed.

It shows in three places: "its docs are out of date" on the Reports page, a warning in
`GET /api/projects/{id}/docs` and `/missing`, and one `doc-fix` finding for the project. Change the
documents and the first two clear at the next sync; the finding is marked quiet at the next check, or
says what is left. If the documents it names are right as they are, mark the finding done or
rejected: the code it was made from counts as known from then on. APEX begins to watch a document from when it last read it in or
imported it, or else from the first sync. All of this is kept in the project's metadata (`doc_freshness`),
and the documents themselves are never changed by it. The event `docs.stale` names the files.

### Documents kept in a project's repo

A project's repo can keep its own copy of the documents (`APEX.md` and the same `docs/` files, in
the format above), as VoltForge's does. `src/scribe/repo_docs.py` brings them into APEX by hand:

    .venv/bin/python -m src.scribe.repo_docs check ~/repos/voltforge       # the files only, no database
    .venv/bin/python -m src.scribe.repo_docs diff VLF ~/repos/voltforge    # what an import takes in, saves nothing
    .venv/bin/python -m src.scribe.repo_docs import VLF ~/repos/voltforge  # takes it in, then syncs

An import only adds: a field APEX has no value for, a task, decision, risk or other row APEX doesn't
have, and a handoff newer than APEX's last one. What APEX already has stays and is listed;
`--replace` takes the file's value for fields and rows too, but never a handoff that isn't newer. `*Missing*` in a file clears nothing, rows the
file leaves out stay (so a known issue or service whose name was reworded comes in as a new row,
and the old one is changed or removed in APEX), and the identity (ID, type, stage, dates) never changes from a file. Files
that name no `apex_id` count as the project the command names; files that name another project's,
anything in them that is wrong or looks like a secret, or a Scribe folder that isn't in sync stop
the import, and nothing is taken in. `check` warns, and still passes, when no file names an
`apex_id`. It never writes to the repo, and it
prints section and field names, never what is in them. The event `docs.imported` says how many
changes were taken in.

Only this format is read. A repo whose documents are in another shape (a README, notes) needs them
written into these files first. GearGame Daily's and DIY Cut List's repos keep theirs in `docs/`
with no `apex_id`, so they import as GGD and DCL: `check`, then `diff`, then `import`.

Every night at 23:40, `src/scribe/handoff.py` writes a handoff for each project in development or live
that something happened in since its last one: merged pull requests and commits (read from the checkout
in `local_path`, without fetching), finished tasks, change requests, decisions, solved issues and
notes. No model is involved. The last handoff a person or a session wrote is quoted for 30 days. There
is no handoff while a section the project needs is empty: the event `handoff.refused` says which.
`POST /api/projects/{id}/handoffs/auto` writes one at once.

### Decision journal

What was decided on each project and why, so that a new session goes on from it instead of opening it
again (`src/scribe/decisions.py`). It is the project's decision log, `docs/decisions.md`, which had
to be edited by hand before. Three ways to add to it, all with the reason:

- Telegram: `/decide APX Backups go to Google Drive because it is free up to 15 GB`, or in parts,
  `/decide APX what | why | what would reopen it`. After a `because`, a single `|` comes before what
  would reopen it: write all three parts for a decision that has the word itself. The answer shows how
  it was read. Plain words and voice memos work too ("log a decision for APX: ... because ..."), after
  your yes. `/decide APX` lists the ones that stand, `/decide APX D-12` shows one with its reasons, and
  `/decide APX ? backup` searches them.
- The dashboard's Decisions page, for all projects, with the fields the short form leaves out: what
  else was considered, what it was about, who decided it and when.
- A Claude session on this PC, which says who decided it:

      .venv/bin/python -m src.scribe.decisions add APX "Backups go to Google Drive" \
          --why "Free up to 15 GB" --reopen "They grow past 15 GB" --by "Claude Code"
      .venv/bin/python -m src.scribe.decisions list APX backup    # also: show APX D-12

When you decide otherwise, log the new one in the old one's place: `/decide APX instead of D-12: ...
because ...`, "Decide otherwise" on the page, or `--instead-of D-12`. The old one stays in the journal
as replaced. "Correct" on the page is for how one is written down, and "Delete" for one logged by
mistake: what a deleted one had replaced stands again, and its number isn't given out twice.

Sessions meet it by themselves: the nightly handoff names the newest eight that stand and says not to
open them again without a new reason, and the context pack for Claude holds `docs/decisions.md`. The
file follows within 15 minutes, and can still be edited: emptying Replaced by makes a decision stand
again. Text shaped like a key or password is refused. No model is involved. `GET`/`POST
/api/decisions`, `GET /api/decisions/{D-n}?project_id=`, `PATCH`/`DELETE /api/decisions/{id}`; module
`scribe` events `decision.created`, `.updated`, `.deleted`, without the words. Replaced by, and that a
decision's context may be left out, are APEX's own, not yet in `apex-project-templates`.

### Context packs (Repomix)

`src/scribe/context_pack.py` packs a project's repo into one file, so that a Claude or Grok session
starts with the project in view instead of digging for it:

    .venv/bin/python -m src.scribe.context_pack APX                     # the whole project, for Claude
    .venv/bin/python -m src.scribe.context_pack APX --only src/ledger   # that part, in full
    .venv/bin/python -m src.scribe.context_pack APX --for grok          # public repos only
    .venv/bin/python -m src.scribe.context_pack APX --tokens 200000     # a longer one
    .venv/bin/python -m src.scribe.context_pack check                   # is Repomix installed

The packs are `for-claude.xml` and `for-grok.xml` (with `--only`, `for-claude-part.xml`) in
`~/.local/state/apex/packs/<KEY>/` (`SCRIBE_PACKS_DIR`), readable only by the user APEX runs as.
APEX sends them nowhere: give Claude Code the path, or attach the file to a chat. The `context-packs`
job writes the first two again every night at 23:55, after the handoffs, for each project in
development or live that has a checkout on this PC.

A pack holds, in at most about `SCRIBE_PACK_TOKENS` tokens (default 80,000):

- the tree of the whole repo, with the first line of what each code file says it is;
- for Claude, the project's documents from Scribe that help with the code: the last handoff first,
  then the overview, known issues, tasks, decisions, tech stack and environment variables (names
  only); never costs or metrics;
- `CLAUDE.md`, `AGENTS.md`, the README (cut when it is very long) and the manifests in full;
- the code as an outline (imports, classes and signatures), the files changed most often in the last
  300 commits first, until the room is used up.

Tests, migrations, lock files, data and styles are only named in the tree. `--only` leaves out the
documents and gives the files under those paths in full, tests too. A file that doesn't fit gets an
outline, or only its name, and one over 400,000 bytes is left out: the command says which.

It reads the main branch as committed, as the checkout last fetched it, and says which commit that
is. If the checkout has never fetched that branch, a pack for Claude is made of the local one, which
may have commits that aren't pushed; a pack for Grok never is. It never reads the working folder, so nothing uncommitted and no `.env` can get in. The rules of
[what never goes to Grok](#what-never-goes-to-grok) hold for every pack, for Claude too: files that
may hold secrets are left out, and anything shaped like a key or token becomes `[redacted]`.
Repomix's own secret check runs after that, and a file it objects to is left out. Repomix itself
only gets a throwaway folder with the chosen files, without APEX's environment or the repo's own
Repomix settings.

A pack for Grok is only made of a repo in `PUBLIC_REPOS` (`src/forge_rules.py`) whose origin is
that repo, while GitHub says it is public, from a commit that GitHub has on that repo's main branch,
and without Scribe's documents. When a repo is taken off that list, the nightly job deletes the packs
made for Grok.

Repomix needs Node 22 or newer and is installed once, by hand, with everything it needs pinned in
`infra/repomix/package-lock.json`:

    cd ~/repos/apex-control/infra/repomix && npm ci --ignore-scripts

Until then the job does nothing. A service's PATH may not have Node: the packer also looks at nvm's,
newest first, and `SCRIBE_NODE_BIN` names another. To move to a newer Repomix, change the version in
`infra/repomix/package.json`, run `npm install --package-lock-only` there and then the line above,
and run `tests/test_context_pack.py` on a PC that has it (CI skips the tests that need it).

### Prompt archive

`src/scribe/prompt_archive.py` keeps prompts that worked, with what each gave and which model did it.
It is the "Prompts that worked" part of the Reuse page (table `prompt_archive`, `/api/prompts`).
`model_runs` still holds no question or answer: only what proved good comes in here.

- **By itself:** each Forge request whose PR was merged, within the hour (the `prompt-archive` job;
  the first run takes in the older ones too). The prompt is the request, and what it gave is what
  the builder said it did, read from the PR with the `gh` login. A PR that can't be read is tried
  again for two weeks. The routing comes from `model_runs` and the events: the model, how many builds it
  took, the tokens, time and cost of them all (not known when a build was stopped), and how many
  commits the PR had at the merge (one: merged as it was built). A request hidden on the Forge page
  is left out, until it is shown there again.
- **By hand:** a Scout answer, with "Keep as one that worked" on the Scout page (never a private
  question), and any other prompt, such as one from a Claude chat, with "Add prompt".

An entry can be rated, tagged, given a note and copied, and the search looks through prompts and
results. "What worked, by model" adds up the archive: for each kind of work, which models did it, how
many of their builds were merged untouched at the first try, the average rating and the median cost. It
counts only what worked, so it doesn't say how often a model failed. Deleting an entry deletes its texts;
a Forge request deleted here is not added again.

Everything shaped like a key, token or password is replaced with `[redacted]` before it is stored, and
the entry says so. A text with a private key in it is not stored: the page says why, and in a Forge
request that text is left out. No model is asked, nothing is sent anywhere, and events never hold the
texts. To see what the next run would add, without saving anything:

    .venv/bin/python -m src.scribe.prompt_archive

## Newsletter and lists (Listmonk)

`infra/listmonk` runs Listmonk, the one newsletter and list manager for every project: lists,
sign-up forms with double opt-in, campaigns and unsubscribes. Its public side (sign-up and
unsubscribe pages, tracking links) is <https://lists.lazerhal.dev>; its admin pages are only at
<https://lists-admin.lazerhal.dev>, behind Cloudflare Access. Listmonk itself can't reach the
internet, apart from the one mail server it sends through. APEX puts newsletters you approved there as
draft campaigns (README: Newsletters) and can't send them. Setup, sending and upgrades are in its README;
every campaign is Hunter's to send.

## Backups

The nightly database dump goes to `F:\APEX-backups` at 3:00. After it, `apex-backup-offsite` saves
Coolify's database and config files and the Listmonk and Plausible stacks (their databases,
Listmonk's pictures, Plausible's visits, their `.env`) to F:, and sends an encrypted copy of the
dump, those archives and the newest `.env` copy to Google Drive. `sudo apex-restore-test` proves a day restores.
Setup, the key and recovery: [infra/backup/README.md](infra/backup/README.md).

## Supervisor

`src/supervisor.py`, a plain script without AI, runs every 20 minutes and tells the owner through
Austin when something is wrong: a service that stopped or keeps restarting, the API, dashboard,
model router, Langfuse, Hermes or database not answering, Claude Code gone from Forge's or Remote Control's tmux session (systemd
does not notice), a question in Forge left open, a change request stuck in the queue or in a build,
scheduled jobs that fail or don't run, or a failed or missing backup. It sends one message when a problem starts, one a day while it
lasts, and one when it is over. It changes nothing, except for Sentinel's restarts (below).

It sends to Telegram itself, so it also works when the bot, the API or the database is down. It
can't report that the whole PC is off or offline, and neither can Uptime Kuma, which runs on it too:
that is the [outside check](#the-outside-check).

    .venv/bin/python -m src.supervisor --dry-run   # print the problems; send and save nothing
    journalctl -u apex-supervisor -n 20            # the last rounds

Install, once, from the live checkout:

    sudo cp infra/apex-supervisor.service infra/apex-supervisor.timer /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now apex-supervisor.timer

To pause it: `sudo systemctl stop apex-supervisor.timer`.

### Sentinel restarts

systemd restarts a service that crashes (`Restart=always`). With `SENTINEL_RESTART=true`, the
supervisor also restarts what systemd can't see or gave up on (`src/sentinel.py`): the API, bot,
dashboard or Forge worker when systemd gave up on it ("failed"), and the API or dashboard when it
runs but its page did not answer at two looks a minute apart. Each restart is an approval request
of type `sentinel.restart` (L4: automatic and logged), and Austin says what it did. If the service
is not back within about a minute, the request's outcome is failed: the type drops to L3, and from
then on Sentinel only tells Hunter what to run. Not while APEX is paused, during a deploy, while the
database does not answer, nor more than once in 6 hours per service. Forge and Remote Control are
never restarted: that would end their work.

The restart needs root. The supervisor unit has `NoNewPrivileges=yes`, so not sudo: a polkit rule
(`infra/polkit/50-apex-sentinel.rules`) lets `systemctl restart` on those four services through only
from inside the apex-supervisor service, never from a shell, Forge, the worker or Remote Control.
It allows nothing else. Once, after a deploy:

    sudo install -m 644 -o root -g root infra/polkit/50-apex-sentinel.rules /etc/polkit-1/rules.d/
    sudo cp infra/apex-supervisor.service /etc/systemd/system/ && sudo systemctl daemon-reload

Check that a shell is still refused (it must say "Access denied" or "Interactive authentication
required"): `systemctl --no-ask-password restart apex-dashboard`.

Then the failure test, on the live machine: it freezes the dashboard (it keeps running but answers
nothing), waits for the timer's next supervisor round, with Sentinel on for the dashboard only,
and checks that Sentinel restarted it and that it answers again. Austin sends what Sentinel did.
The dashboard stays frozen until that round: up to 20 minutes, then about 3 more:

    .venv/bin/python -m src.sentinel drill

Once it has passed, add `SENTINEL_RESTART=true` to `.env`; the next round uses it. To take the root
step back: `sudo rm /etc/polkit-1/rules.d/50-apex-sentinel.rules`.

### The outside check

A small program on Cloudflare (`infra/outside-check`) hears a sign of life from the PC every 5 minutes
(`src/outside_check.py`, `apex-signal.timer`). After 15 minutes of silence it sends the owner a Telegram
message from a bot of its own: the PC is off or frozen, or the internet is out. It also says when the
supervisor has stopped or the tunnel is down while the PC is on, and when each is over. A shutdown from
Austin or the Machine page is announced to it, so it stays quiet for a day then. When the check itself stops,
Austin says so.

It does nothing until its one setup command has run:
[infra/outside-check/README.md](infra/outside-check/README.md).

## Machine readings

`src/machine/` reads the PC every minute for the Machine page, keeps the history, and tells the
owner through Austin when something runs hot or full. It only looks: it never changes anything on
the machine.

- **From WSL, by APEX itself** (the `machine-readings` job): each GPU through `nvidia-smi` (use,
  VRAM used and total, temperature, power, and the fan where the driver shows it), WSL's CPU use
  and load, WSL's memory and swap, and the free space of each disk in `MACHINE_DISKS`. In WSL the
  CPU and memory figures are WSL's own, not the whole PC's. `nvidia-smi` is looked for on the PATH
  and then in `/usr/lib/wsl/lib`.
- **From Windows**: CPU, board and drive temperatures, the fans, the GPU hot spot and Windows' own
  CPU use come from LibreHardwareMonitor through the Windows agent (Morpheus,
  `windows/morpheus_agent`); Windows' memory use comes from Windows itself, since
  LibreHardwareMonitor's RAM readings stay off. Each power plan's sleep and hibernate timers on
  wall power (the never-sleep guard, `power.plan.<plan>.sleep_ac_min` and `.hibernate_ac_min`,
  0 meaning never) come from Windows' own power settings. Fans and pumps LibreHardwareMonitor can't
  see, such as Corsair's iCUE ones, come from Fan Control's own live readings, under the names they
  have there. The agent sends them to
  `POST /api/machine/readings`; the names it uses are in `src/machine/windows.py`. While it isn't
  running, the Machine page shows the Windows source as not connected.

Every reading is kept for 7 days; each hour is also kept as one row per sensor (lowest, highest,
average) for 180 days, written by the `machine-history` job at 5 past each hour, which also
deletes what is past its time. Ended alerts are kept for 180 days.

The page reads `GET /api/machine/now` (the newest reading of each sensor, whether each source is
sending, the open alerts, and `unused_fans`: the fan plugs that never turned in all the hours kept, at
least 24 of them, which the page leaves out and names in one line), `GET /api/machine/history?sensor=gpu0.temp_c&sensor=cpu.util_pct&hours=24`
(at most about 360 points per sensor), `GET /api/machine/alerts` and `GET /api/machine/rules`.

The dashboard's Machine page (`/dashboard/machine`) shows whether each source is sending, any open
alert, the newest readings in groups (GPU, CPU, memory, disks, and the temperatures and fans once
Windows sends them), history charts over 1 hour to 180 days with each alert limit drawn in, the
GPU broker's queue and holds (`GET /api/gpu`), and the recent alerts and rules. What waits for you
(an open alert, a power outage, a mode to approve, a fan curve to change) stands at its top, over links
to each part. It refreshes every minute. The sensors the Windows agent is expected to send (`EXPECTED` in `src/machine/windows.py`)
already have a group and a chart, matched by name in `src/dashboard/lib/machine.ts`. Any other
sensor shows in the Now cards (in its GPU, disk or fan group by name, else under "Other readings")
but gets a chart only once a pattern in `CHART_SPECS` there matches it.

    .venv/bin/python -m src.machine.collect     # print one round of readings; saves nothing

### Alerts

The rules are `RULES` in `src/machine/alerts.py`. An alert starts when a sensor's last few
readings (one a minute) are all over the rule's limit, and is over once its last few are all at or
under the clear level, which is a little lower:

| Rule | Sensor | Starts over | Over at or under | Readings |
| --- | --- | --- | --- | --- |
| GPU temperature | `gpu*.temp_c` | 85°C | 78°C | 3 |
| GPU hot spot (Windows) | `gpu*.hotspot_c` | 100°C | 90°C | 3 |
| GPU memory | `gpu*.vram_used_pct` | 97% | 90% | 10 |
| CPU temperature (Windows) | `cpu.temp_c` | 86°C | 80°C | 3 |
| WSL memory | `mem.used_pct` | 95% | 85% | 5 |
| PC memory (Windows) | `host.mem.used_pct` | 95% | 85% | 5 |
| Disk space | `disk.*.used_pct` | 90% | 85% | 3 |
| Plan sleep timer (Windows) | `power.plan.*.sleep_ac_min` | 0 min (Never) | 0 min | 2 |
| Plan hibernate timer (Windows) | `power.plan.*.hibernate_ac_min` | 0 min (Never) | 0 min | 2 |
| Never-sleep guard can't see (Windows) | `power.guard.unseen` | 0 | 0 | 2 |
| The watch over the cooling | `watch.*` | see Fan curves below | | 1 to 3 |

The CPU slows itself down to stay at 89°C (AMD's limit for the Ryzen 7 7800X3D), so its alert starts
under that: a limit of 90°C would never be passed.

The three before the watch are the never-sleep guard: the build node must never sleep or hibernate on wall
power, so every power plan Windows has is watched, not only the one in use, since the modes switch
plans. Their message says which plan, and to set its timer to Never in Power Options; the display
turning off is fine and isn't watched. The third says when the guard itself is blind: timers
Windows wouldn't give, sleep-enabled plans past the 20 sent, or a round whose read failed. Battery timers aren't watched: on the UPS's battery the
UPS-safe shutdown flow decides.

Austin sends one message when an alert starts and one when it is over. Telling the owner is the
master plan's `sentinel.monitor` action (L4), so each message is filed as an approval request of
type `sentinel.monitor.alert`: at L4 it is approved at once, sent, and listed in the morning brief.
While APEX is paused, or if the type has dropped to a lower level, it waits instead, and Austin's
approval notice is the message. A message that could not be sent is tried again the next minute.

`MACHINE_MONITOR=false` turns the readings off, `MACHINE_ALERTS=false` only the alerts. When
`nvidia-smi` is there but fails, or a message can't be sent, the job counts as failed and the
supervisor says so; the other readings are still saved.

### Fan curves

APEX looks at how the Fan Control profiles do and tells you what to change in them. **It only
suggests: nothing in APEX or the Windows agent writes a Fan Control config or changes a curve, and it
never starts a load.** Two parts:

**The check** (`src/machine/fan_check.py`, the `fan-check` job, every 15 minutes) reads the curves of
each config listed in the agent's `fan_control.configs` (`GET /fans`, read only), and sets the last 7
days' temperatures beside the profile that was on at each minute. From normal use it takes the steady
heavy loads and the idle times (the first 8 minutes of each don't count, a water cooler needs that
long) and judges each profile against what it should manage under heavy load:

| Profile | CPU | GPU |
| --- | --- | --- |
| Normal | 80°C | 78°C |
| Quiet Build, Covert | 83°C | 80°C |
| High Performance | 80°C | 75°C |

These are APEX's own choice (`TARGETS`), under the makers' limits (`PARTS`): 89°C for the Ryzen 7
7800X3D ([AMD](https://www.amd.com/en/products/processors/desktops/ryzen/7000-series/amd-ryzen-7-7800x3d.html),
"Max. Operating Temperature") and 90°C for the RTX 4070 Ti SUPER
([NVIDIA](https://www.nvidia.com/en-zz/geforce/graphics-cards/40-series/rtx-4070-4070ti/), "Maximum
GPU Temperature"). By plain rules, no model, it then says which curve to change, at which temperature,
from what to what, and why:

- A part that stays too warm gets more air there. While anything needs more air, nothing is made quieter.
- 5°C under the maker's limit some fan (a pump isn't one) must be at 80% or more, whether or not it ever got that warm.
- A profile with a lot of room is made quieter, except High Performance: at most 10 points at a time,
  never under 30%, never a pump, and never a fan whose own temperature APEX can't see.
- A fan's own Offset and Minimum in Fan Control count: what matters is how fast the fan runs.
- A curve on a temperature APEX doesn't take (the cooler's water, one part of the CPU), or one that
  reaches the fan only through an average, can't be worked out. Its fans get more through their Offset.

Austin sends one message per profile with a change, one when a profile looks good, and nothing more
until something new comes up. They go out between 8 AM and 10 PM and not while the GPU is held for
gaming. Once Fan Control saves the change, APEX sees it, measures again and says what it did. If a
profile was used for 3 hours over 3 days and its heavy load never came up, Austin offers a 20-minute
test that you start yourself, once. The Machine page lists the open changes, those you made and what
came of them; `/fans` shows the same and looks again at once; `/fans done <mode>` and `/fans skip
<mode>` answer one.

Which profile is on comes from the switches APEX made itself (a mode, or a config on its own), and
from Fan Control's own note of its last config, which it writes only when it closes. So a config you
pick in Fan Control's window is known after its next restart, and until a mode was picked once APEX
can't say which one is on.

**The watch** (`src/machine/fan_watch.py`, every minute with the readings) saves what it finds as
`watch.*` readings, 0 while all is well, so each problem is an alert as above: one message when it
starts, at any hour, and one when it is over.

| What | When | Told after about |
| --- | --- | --- |
| Too hot | CPU over 86°C, GPU over 85°C, hot spot over 100°C | 3 minutes |
| A stopped fan | under 50 rpm with its part at 60°C or more (the card's own: 65°C), unless its curve lets it rest, or may | 5 minutes |
| A fan that doesn't speed up | asked for 25 points more than before, and no faster | 3 to 5 minutes |
| Hotter than usual | 10°C over the week's usual for the same power draw in the same profile | 10 to 15 minutes |
| A silent sensor | no CPU, GPU or fan reading, or nothing from Windows at all | 10 minutes |
| No speeds from Fan Control | it runs, but no longer gives the speeds of its own fans and pumps: one message, not one for each | 10 minutes |
| Fan Control closed | the agent doesn't see it running | 3 minutes |
| Another profile than the mode's | as far as the above shows | 15 minutes |

"Over" is said only once the watch has seen it: a fan that stands still in a PC that cooled down keeps
its alert until it turns. The speeds of iCUE fans and pumps come from Fan Control, and each is watched by
the curve that drives it. While Fan Control is closed or doesn't give them, they count as not seen,
never as stopped; "hotter than usual" is then how a stopped pump or fan shows. It needs an hour of readings at that power draw
first. An overheating alert doesn't wait for any of this.

Both are on once `APEX_MORPHEUS_KEY` is set; `FAN_CHECK=false` turns both off. The agent must be at
least version 1.5.0, the first that reads the files and the speeds of Fan Control 291 (`windows/morpheus_agent/README.md`, Updating it).

    .venv/bin/python -m src.machine.fan_check     # print what it sees now; saves and sends nothing

### Shutdown and restart

`/shutdown [reason]` and `/reboot [reason]` in Austin, or Shut down and Restart on the Machine page
(`POST /api/machine/power` with `{"action": "shutdown"}` or `"reboot"`), file one approval request:
`machine.shutdown` or `machine.reboot`, both L3 in the master plan's table and never promoted to a
more automatic level. A counted failure (the agent refused it or `shutdown.exe` failed) drops it
to L1, only a suggestion; a missed 5-minute window, an unsure answer or a shutdown Windows already
had leave the level as it is. From L1, `/promote machine.shutdown` (or `machine.reboot`) brings it
back to L3, never higher. Nothing happens until you `/approve A-n` and send the `/confirm A-n <code>` line within
60 seconds (or Approve and Confirm on the dashboard). The `morpheus-actions` job runs every minute
and asks the Windows agent at its next round, unless an older Morpheus request is still waiting
ahead of it (requests run oldest approval first). If more than 5 minutes have passed since the
confirm, it is given up without being sent. The agent runs Windows' own `shutdown.exe` with the
notice set in its settings (`shutdown_delay_seconds`, 60 by default and at least, at most 600), and Austin says
when the PC goes down. `shutdown /a` at
the PC cancels it during the notice. Then Windows closes every program, unsaved work included, and
APEX, WSL and Austin go down with it. A shutdown is announced to the
[outside check](#the-outside-check) first, if that is set up, so it raises no alarm.

Before filing, APEX checks that the agent answers and that its settings turn the action on
(`allow_shutdown`, `allow_reboot` in `morpheus.json`, both off in the example): otherwise the
request is refused with the reason and nothing is filed. A request that does fail at the agent
drops the type to L1, where APEX only suggests it, until you bring it back to L3 with
`/promote`. The only automatic shutdown is the UPS one (`machine.ups_shutdown`, below).

## UPS and the safe shutdown

`src/machine/power.py` watches the UPS (the APC Smart-UPS SMART1500RM2UN) every 15 seconds (the
`ups-watch` job), keeps the power event log, and after a power loss shuts the PC down safely.
Reading the UPS is `src/machine/ups.py`; it is off until `UPS_SOURCE` says where to read it:

| `UPS_SOURCE` | Where the UPS's state comes from |
| --- | --- |
| `off` (default) | nowhere: nothing is watched |
| `morpheus` | the UPS on USB to Windows, which sees it as a battery: the Windows agent's `ups.*` readings, once a minute |
| `nut` | a NUT `upsd` (`usbhid-ups` driver) on `UPS_HOST:UPS_PORT` (3493), UPS `UPS_NAME` |
| `apcupsd` | apcupsd's network server on `UPS_HOST:UPS_PORT` (3551), as `apcaccess` reads it |

`UPS_HOST` may only be this PC (127.0.0.1, or the Windows host on WSL's network), checked at start
and before each read: a false "on battery" could shut the PC down. Neither daemon needs a login.

When mains goes, Austin says so at once, with the charge, the runtime and the time APEX will shut
down: the cancel window, `UPS_CANCEL_MINUTES` (5). `/ups cancel` in Austin, or Cancel shutdown on
the Machine page, stops it for this outage (owner only); mains coming back stops it too. At the
window's end, still on battery, APEX files a `machine.ups_shutdown` approval request, the master
plan's one automatic shutdown (L4): approved at once, unless APEX is paused or the type was
dropped after a failure, when it waits for `/approve` like any other. Then the flow runs:

1. Pause APEX (`/pause`: no new builds, nothing approved automatically) and hold all GPU work
   (a `ups` hold).
2. Save each project's markdown documents (a Scribe sync).
3. Stop the containers of the compose projects in `UPS_STOP_PROJECTS` (hermes, langfuse,
   litellm, searxng). APEX's own Postgres is never stopped: APEX needs it until the end. Which
   containers it stopped is noted in `UPS_STATE_DIR` first, since their restart policy would
   keep them down after the reboot.
4. Ask the Windows agent to shut Windows down (its `ups_shutdown` action, in 60 seconds). The
   agent does it only while Windows itself sees the PC on the UPS's battery.

A step that fails is logged and the next one still runs. If Windows wasn't shut down, APEX starts
the containers again, stays paused and says what failed; the outcome counts against the type
(it drops to L3, and from then on the shutdown waits for your OK), unless the agent couldn't be
reached or power came back at the last moment. The same holds when Windows took the shutdown but
the machine hasn't booted since and APEX is still running 12 minutes later (a correction then
counts against the type); until then, power coming back changes nothing, since Windows may still
carry the shutdown out. When the PC has booted again after the shutdown, APEX starts the stopped
containers, ends the GPU hold and tells you; it stays paused until `/resume`. "Booted again" needs
both WSL's kernel boot time and Windows' own boot time (the Morpheus agent gives it in `/health`,
from Windows' uptime) to be after the shutdown: an APEX restart, a `wsl --shutdown` or an agent
restart doesn't count. If either time can't be read yet (the agent not answering), APEX waits
before deciding either way.

A battery at `UPS_CRITICAL_CHARGE_PCT` (30%) or `UPS_CRITICAL_RUNTIME_MIN` (8 minutes), or one the
UPS says is low, starts the flow at once, even after a cancel or a flow that failed (once per
outage; APEX is paused by then, so that try waits for your `/approve`): the PC would lose power
anyway. The `ups.*` readings that `UPS_SOURCE=morpheus` goes by are taken only with the Windows
agent's own key.
A lost signal is told once: 2 minutes after the last read for `nut` and `apcupsd`, and about 3
minutes after the agent's last reading for `morpheus` (its readings count that long). A countdown
already going on goes on.

`UPS_SHUTDOWN=false` (the default) logs and tells, and never shuts down: turn it on once the drill
has passed. `GET /api/machine/power` gives the settings, the last reading, the outage and flow,
the event log and any containers waiting to start; the Machine page's Power section shows it.

    .venv/bin/python -m src.machine.power status
    .venv/bin/python -m src.machine.power drill                  # simulated power loss, dry
    .venv/bin/python -m src.machine.power drill --cancel-minutes 1
    .venv/bin/python -m src.machine.power drill --real --confirm "shut down"   # the real steps

The drill runs a simulated power loss (a UPS on battery, draining) through the real watch, with
Austin's real messages, each starting "Drill:". Dry, it files no request and pauses, stops and
shuts down nothing, and `/ups cancel` ends it. `--real` files the request and runs the real
steps; the agent then shuts Windows down only if the UPS really is on battery, so with the UPS on
mains it ends at the agent's refusal (APEX starts the containers again and stays paused: `/resume`
after). The full test is a real one: the UPS unplugged from the wall, with `UPS_SHUTDOWN=true` and
a short `UPS_CANCEL_MINUTES`. The drill refuses to start during a real outage, and the job takes
no round while it runs.

## The Nexus map

The Map page (`/dashboard/map`) shows every module of APEX in 3D, your projects around them and the traffic
between them, with the same in a list under it. Core is the glass ball in the middle. Height says what a
module is for: on top how you steer APEX (Austin, the dashboard), in the middle what does the work, below
what watches the sites and runs the PC. Tap anything and the camera flies there; drag to turn the map.

**Colors.** A project has its own color, by the order the projects were made in, and its events carry it.
Orange says one thing: it waits for your OK (an open approval request, at its project, or at the module that
asked; not an L1, which only suggests). Red needs a look. The modules are the color of glass. Twelve projects are shown at most: those
being built or waiting for your OK first, then those that changed last.

**Full screen** is made for a TV or a spare monitor: the map in the middle, and at the sides what waits for
your OK, the work now, the events, the projects and the PC's readings. `/dashboard/map?full=1` opens it at
once, for a bookmark. While 3D is off, the lists take the map's place. Requests show their number (A-31) and
never their title, as it hangs in a room.

**Traffic is events, and nothing else.** `GET /api/nexus` (`src/nexus.py`) reads the last 24 hours of the
`events` table. Each event names the part that wrote it (`source`), the module it belongs to and, for some,
who asked (`actor`); `travel()` turns those into "from this module to that one". An event that names
only one end is that module's own work and draws no line. One that names a project goes on from its module
to that project. So two things are left out on purpose: requests
that don't say who made them, and the good runs of jobs that run many times a day, which write no event
(the list still says when a module's jobs last ran). A payload never leaves the API.

A new part that writes events goes into `SOURCES` there, or `OUTSIDE` if it is no module; a test fails
until it does. A new module also gets a place in `SPOTS` (`src/dashboard/lib/nexus.ts`).

**States in words.** Needs a look: a job failed, missed its run or was cut off, the scheduler or the Forge
queue stands still, a machine alert is open, or the readings from Windows stopped within the last week. Paused: `/pause`, or Hermes while a game
runs. Working: a job or a build runs, or requests wait. Fine, or Quiet when nothing was logged for a day.

**Live.** The page listens to the event stream (`/api/events/stream`), and asks for the map again when an
event comes, at most twice a second, and once a minute besides. A new event travels its line as a bright
dot, red when it ended in an error. The smaller dots on a line are its events of the last 15 minutes, going
round (24 at most), with ten more and twice as fast while work runs there: a build, or a scheduled job.
The specks in the ball are the day's events, 600 at most. While the tab is hidden nothing runs, the stream included; what
happened meanwhile, or while the PC slept, is in the counts and never travels late.

**It gives way.** The map turns slowly and is drawn 30 times a second at most, with no more pixels than a
2560 by 1440 screen has. "Stand still" on the page stops that for good on that device: then it is drawn
only when something changed. In a hidden tab, or scrolled away, it isn't drawn. How much it may do follows
the GPU broker:

| On the PC | The map |
| --- | --- |
| A `gaming` hold (`/gpu gaming`, or Morpheus sees a game), or a shutdown after a power loss | No 3D: the list. "Show 3D anyway" draws it standing still, for another device, until the game ends or the tab is hidden |
| An `in_use` hold, a model at work, Quiet Build or Covert mode, or the card over 70% busy | 3D, standing still: a line lights up when an event passes |
| Anything else | 3D, with events that travel |

A device that asks for less motion gets the list first. One that can't run 3D, or only on its
processor, gets the list. The 3D comes from three.js (MIT), about 140 KB, loaded only on this page. The glow is made of
soft round pictures, with no shader and no pass over the finished frame.

There is nothing to set up.

## GitHub ingestor and the Integrations page

Sentinel's GitHub ingestor (`src/github_ingest.py`, the `github-ingest` job) runs every 30 minutes.
For each live project whose `github_repo` is a GitHub repo (`https://github.com/owner/name`,
`git@github.com:owner/name.git` or `owner/name`) it reads the default branch, visibility and last
push, the commits on the default branch in the last 7 days (one page: 100 shows as "100+"), the
newest commit and its CI, and the open PRs (the 100 last updated, counted in full with one search
call when there are more) with the CI of the newest 20. CI is one state from the check runs (up to
200) and the commit statuses together: failure if anything failed, else pending if anything still
runs, else success, else none; partial when there were more runs than it read and none of the
read ones failed, and unknown when GitHub has no checks for that commit (a fork PR's head). After 3 minutes
on one repo, the remaining PRs' CI is left unread (a PR left out this way shows the CI last read
for the same commit, marked "last read", and goes first next time), and after 14 minutes the run starts no further
repo (they keep their last read and go first next time, and so does a repo whose PRs' CI was left
unread), inside the job's 20-minute timeout. It goes into `repo_activity`, one row per
project. A repo that can't be read keeps its last good data, with the error; a project without a
GitHub repo keeps no row.

`gh` gets no `GH_TOKEN` or `GITHUB_TOKEN` from APEX's settings: the child process only has
`PATH`, `HOME` and the like (`child_env` in `src/forge_worker/runner.py`), so it always reads
with the saved gh login.

It only reads, with `gh api` and the gh login of the user APEX runs as (the login the Grok reviews
use; `GH_CONFIG_DIR` picks another). No token of its own. A private repo shows only if that login
can see it. The job fails (and the supervisor says so) only when no repo it tried could be read,
which usually means gh itself: `gh auth status` as that user. `GITHUB_INGEST=false` turns it off.
To read once without waiting:

```sh
.venv/bin/python -m src.github_ingest
```

`GET /api/integrations` and the dashboard's Integrations page show, for each live project, its
services from its docs (`docs/integrations.md`: name, status, tier, criticality, the service's own
dashboard link when it is an http(s) address) and its GitHub part: connected, read failed (with
why), not read lately (no good read in 90 minutes), not read yet, not a GitHub repo, or no repo;
the newest commit, commits in 7 days, CI, and the open PRs with their CI.

## Service ingestors

Sentinel's service ingestors (`src/service_ingest`, the `service-ingest` job) run every 30
minutes and read what each project's hosting, database, search and traffic look like now, for
the Integrations page. Each source reads nothing until its own settings are set in `.env`; the
values name a project by its key (`GGD`, `DCL`), and a key may come more than once (two Render
services). Everything is read-only: GET requests only, plus Railway's GraphQL query, Search
Console's `searchanalytics.query` and GA4's `runReport`, which read. Keys go only in a request header to the service's
own address: no proxy, no redirects followed, never in a log, an error or the page.

| Source | What it reads | Settings | Key to make |
|---|---|---|---|
| Railway | The service's last 10 deployments: the live one, the newest one, its commit and its `*.up.railway.app` address | `RAILWAY_SERVICES=GGD=projectId/environmentId/serviceId`, `RAILWAY_TOKENS=GGD=token` | A project token (Project settings, Tokens) for the production environment: Railway's narrowest kind, one environment of one project. Railway has no read-only token. Older tokens are UUIDs and the ones Railway makes now are longer (50 characters); both are taken, as written, with no quotes around them (32 to 200 characters, no spaces, quotes, backslashes, commas or `$`, which the `.env` loader would expand) |
| Render | The service (suspended or not, its address) and its last 10 deploys | `RENDER_SERVICES=DCL=srv-...` (one per service), `RENDER_API_KEY=rnd_...` | An API key (Account settings, API keys). Render's keys reach the whole account and have no read-only kind |
| Supabase | The project's status (healthy, paused, coming up), Postgres version and region, and the health of db, auth, rest and storage | `SUPABASE_PROJECTS=DCL=ref`, `SUPABASE_ACCESS_TOKEN=sbp_...` | A scoped access token (Account, Access tokens): start from No access, give Project admin: Read on the one project, nothing else |
| Search Console | Clicks, impressions, click rate and average position for the 7 days ending 3 days ago (Google's data lags), the change on the 7 days before, and the top 3 queries. Every 6 hours | `SEARCH_CONSOLE_SITES=GGD=sc-domain:example.com` (or `https://example.com/` for a URL-prefix property) | None: the Google login from `scripts/google_auth.py`, which now also asks for `webmasters.readonly`. Turn on the Google Search Console API in the Google Cloud project first, then run the script again |
| GA4 | Users, sessions, page views and engagement rate for the last 7 full days (GA4's own "7daysAgo" to "yesterday", in the property's time zone), the change on the 7 days before, the top 3 pages by views and the top 3 channels by sessions. A week with no visits needs a look: the GA4 tag may have come off the site. Every 6 hours | `GA4_PROPERTIES=GGD=123456789`: the property ID, the number in GA4's Admin, Property details (not the `G-...` measurement ID) | None: the same Google login, which now also asks for `analytics.readonly`. Turn on the Google Analytics Data API in the Google Cloud project first, then run the script again. The Google account needs at least Viewer on the property. After adding `GA4_PROPERTIES` to `.env`, restart the API (`sudo systemctl restart apex-api`) before reading by hand: the scheduled job runs in the API and reads the settings when it starts, so until then it takes the GA4 row for one taken out of the settings and drops it |
| Anthropic API | What the project's own API key (or workspace) cost on each of the last 30 full UTC days, per model, from Anthropic's Usage and Cost Analytics API (`GET /v1/organizations/analytics/cost`). The page shows the 30-day and 7-day cost, the top models and how far Anthropic's data is complete (it lands within 4 to 24 hours). Each read replaces those days in `api_spend_days`, only days Anthropic says are complete (a partial day is read again next time, and a 30-day piece that comes back empty with no completeness date leaves its stored days alone), and Ledger adds them to the project's paid model spend (Costs page and `/costs`). `api_spend_reads` keeps how far each target's history is complete: a read starts there, or 30 days back if that is earlier, so a gap left by an outage is filled. Until it has complete days, a read goes back to Jan 1, 2026 (Anthropic's first day; up to 365 days) in 30-day requests, so Ledger's longer windows have the history. Costs without a completeness date, a longer report with a page that has none, and an answer that doesn't say whether there is more are refused rather than stored. The feed needs a look when the first days it asked for aren't vouched for, since the history can't move past them. The days stay while the target is named in `ANTHROPIC_COST_TARGETS`, even with the admin key taken out; they go with the target. List key IDs or workspaces, not both, or a key inside a listed workspace would count twice. Every 6 hours | `ANTHROPIC_COST_TARGETS=DCL=apikey_...` (the key's ID, shown with the key in the Claude Console's API keys list; never the key itself) or `DCL=wrkspc_...` for a whole workspace, `ANTHROPIC_ADMIN_KEY=sk-ant-admin...` | An Admin API key (Claude Console, Settings, Admin keys; only an organization's admins can make one, and an individual Console account has to set up an organization first). It can read and manage the whole organization, so it goes into Bitwarden first; APEX sends it only to that one cost address, with GET. Give it an expiry and rotate it |

Stripe and Gumroad are not read again: the page shows how Ledger's hourly reads went and each
project's income for the last 30 days, from its own tables (Income (Ledger)). Metricool is not
read: its API needs Metricool's paid Advanced plan, and APEX stays on its free plan for now.

Health, for the page's colour: good (running as it should), needs a look (a deploy failed but an
older one still serves, or the first deploy is still building), down (the running deploy
crashed, nothing recent is live, the service is suspended, the Supabase project is paused or a
service is unhealthy), or unknown. A target that can't be read keeps its last good read, with
the error; a target taken out of the settings loses its row on the next run. A part with no good
read for 90 minutes (Search Console and GA4: 6 hours more) shows as not read lately. The job fails, so
the supervisor says so, only when every target it tried failed. `SERVICE_INGEST=false` turns it
off. To read once without waiting:

```sh
.venv/bin/python -m src.service_ingest
```

## Findings from Sentry and Plausible

Sentinel's findings ingestor (`src/findings_ingest/`, the `findings-ingest` job) runs every hour
and turns Sentry errors, Plausible traffic and PostHog's app funnel into findings: rows of
`recommendations`, which the
Findings page, `/recommend`, the Reports page and `/weekly` already show. It only reads. Each
source stays off, and nothing fails, until its settings are all there; then the other still runs.

**Sentry.** For each `KEY=org/project` in `SENTRY_PROJECTS` (a key may repeat: DCL has a backend
and a frontend project), one `GET /api/0/projects/{org}/{project}/issues/` with
`query=is:unresolved lastSeen:-24h`, `statsPeriod=24h` and `sort=freq`, 100 issues at most. That
endpoint takes the project's slug with only `event:read` (Sentry lists it as deprecated beside the
organization's issues, which wants the project's numeric id). Each issue with events in its 24h
stats is one `bug-fix` finding. Sentry's user count is not limited to the 24 hours, so it ranks
only an issue first seen today:

| Severity | When |
| --- | --- |
| critical | a fatal error (a crash), or 1,000+ events in 24 hours, or a new issue with 100+ users |
| high | Sentry says escalating or regressed, or new today with 10+ events or 20+ users, or 100+ events in 24 hours |
| medium | any other error, and an unhandled exception at any level |
| low | a handled warning, info or debug message |

The finding says how many events in 24 hours and users (all-time unless the issue is new), the
level, Sentry's own status, where it happened, and a link to the issue (made from the org and the
issue's id, never taken from Sentry's answer). An issue in another shape than Sentry documents is
skipped and logged; the rest of the project is still read, but not counted as read whole.

**Plausible.** For each `KEY=domain` in `PLAUSIBLE_SITES`, Stats API v2 (`POST /api/v2/query` at
`PLAUSIBLE_URL`; Plausible CE 2.1 or newer) for the last 7 whole days, up to yesterday in
`APEX_TIMEZONE`, and the 7 before them. A site with under 50 visitors the week before gets nothing,
since small numbers swing. Otherwise:

| Severity | When | Type |
| --- | --- | --- |
| critical | visitors at 5% of the week before or less: the script may be gone, or the site down | bug-fix |
| high | visitors down 40% or more | traffic-opportunity |
| medium | visitors down 25% or more | traffic-opportunity |
| medium | bounce rate up 15 points or more | ux-improvement |
| low | visitors up 50% or more: see what drove it | traffic-opportunity |

The finding gives both weeks' visitors, pageviews, bounce rate and visit length, and this week's
top sources (one more query, only when there is a finding).

**PostHog.** For each `KEY=id` in `POSTHOG_PROJECTS`, one HogQL query (`POST
/api/projects/{id}/query/` at `POSTHOG_URL`) that counts the app's funnel events in the same two
weeks as Plausible: `$pageview`, `plan_generated`, `upgrade_prompt_shown`, `upgrade_clicked` and
`checkout_started` (the events DIY Cut List sends, project-planner `client/src/lib/analytics.js`).
The query is APEX's own text (the event names and the two weeks' bounds), never anything read
from elsewhere. A project with under 50 page views the week before gets nothing. Otherwise:

| Severity | When | Type |
| --- | --- | --- |
| critical | page views at 5% of the week before or less: the key may be gone from the site, or the site down | bug-fix |
| high | page views held up but plans made fell to 5% or less (with 10+ plans the week before): plan making may be broken | bug-fix |
| high | plans made down 40% or more, page views down less than 25% | ux-improvement |
| medium | plans made down 25% or more, page views down less than 25% | ux-improvement |
| medium | of the upgrade prompts shown (10+ in each week), the share that led to checkout fell 15 points or more | monetisation |
| low | plans made up 50% or more | traffic-opportunity |

The finding gives both weeks' counts of each event. Its source reads `Source: posthog 123456
plans 2026-W52`, kept for its ISO week like Plausible's.

**One finding each.** A finding's last supporting signal is its source (`Source: sentry
hal-builds/geargamedaily/123`, `Source: plausible geargamedaily.com visitors 2026-W52`), and later runs find it by
that, so nothing is made twice. An open finding (new, reviewed, accepted, in progress) gets its
severity and numbers brought up to date, and keeps its status. A rejected one is never touched
again. A done one stays done, unless it is a Sentry issue still happening 24 hours after it was
marked done (or one Sentry calls regressed): then it is new again, and says it came back. A
Plausible finding is kept for its ISO week; a visitors finding still open from an earlier week is
updated rather than made again. When a Sentry project or Plausible site was read whole (for
Sentry, fewer than 100 issues came back and every one could be read; for Plausible, the week before
had 50+ visitors, so the two weeks could be compared) and an open finding of it got nothing this run, it has
stopped (no events in 24 hours or resolved in Sentry, or traffic back in range): it is marked
quiet once (severity low, "Quiet at the last read" with the time, its rationale says so) and keeps
its status; if it starts again, the next run brings it all back. A new or reopened finding is a `finding.created` or
`finding.reopened` event (module sentinel). One save runs at a time (a Postgres advisory lock,
so a hand run during the hourly job waits), and it holds the findings it reads until it commits,
so a status Hunter sets meanwhile waits for it and then stands.

**Failures.** A Sentry project or Plausible site that can't be read (wrong name, refused token,
down, or for Plausible a count that is not a number) is logged in APEX's own words, never the source's answer; the others are still read and
saved, then the job fails naming what failed, so the supervisor says so. A key in
`SENTRY_PROJECTS` or `PLAUSIBLE_SITES` with no live project fails it the same way.

**Settings** (`.env`; tokens go into Bitwarden first):

- `SENTRY_TOKEN`: a Sentry personal token (User settings, Personal Tokens) with only
  **event:read**; or an internal integration with only Issue & Event: Read. Organization tokens
  (`sntrys_`) can't read issues.
- `SENTRY_PROJECTS`: `GGD=hal-builds/geargamedaily,DCL=hal-builds/diycutlist-backend,DCL=hal-builds/diycutlist-frontend`
- `SENTRY_URL`: `https://sentry.io` unless Sentry is self-hosted.
- `PLAUSIBLE_URL`: the Plausible address APEX reaches: `https://plausible.lazerhal.dev`, the one in
  `infra/plausible` (its README has the setup, the sites and the key).
- `PLAUSIBLE_KEY`: a Stats API key (Plausible: Account settings, API keys, Stats API).
- `PLAUSIBLE_SITES`: for example `GGD=geargamedaily.com,DCL=diycutlist.com`, each domain exactly
  as the site is named in Plausible.
- `POSTHOG_KEY`: a PostHog personal API key (PostHog: Settings, Personal API keys) limited to the
  DCL project, with only the **Query: Read** scope. Not the `phc_` project key the site uses.
- `POSTHOG_PROJECTS`: `DCL=123456`, the project id from PostHog's project settings.
- `POSTHOG_URL`: `https://us.posthog.com` (the default) or `https://eu.posthog.com` for an EU
  project.
- `FINDINGS_INGEST=false` turns the whole job off.

**When the page is empty.** `GET /api/findings/check` gives the job's last run (when it ended
and whether it went well, as the scheduler recorded it), its next run, and which sources are set
up, with no error text. The Findings page shows it under an empty list ("Last checked 2:20 PM (40
min ago): nothing new to report. Next check 3:20 PM."), and says so instead when the last run failed,
was missed or interrupted, never ran, or nothing is set up. A run with no source set up is
recorded as skipped (a job's run may return `SKIPPED`), so it never counts as a check. A next
check more than 15 minutes past its time reads as overdue: the scheduler may be stopped.

To see what it would make without writing anything, then to run it once:

```sh
.venv/bin/python -m src.findings_ingest --dry-run
.venv/bin/python -m src.findings_ingest
```

## Daily findings (Oracle)

Every morning at 6:30 the `daily-findings` job looks across everything APEX has stored about each project
and says what is worth doing next: a few ranked findings, each with the numbers it rests on, where they are
from, when APEX read them, and one next step. Plain rules decide (`src/daily_rules.py`); nothing is called
outside this PC. It is L1: it only suggests.

| Finding | When | Severity |
|---|---|---|
| A hosted part is down | Railway, Render or Supabase says so for a project in development or live | critical when live, else medium |
| Checks fail on the main branch | As the GitHub ingestor last read it | high when live, else medium |
| GA4 counts nobody | No visits in 7 days while Google's search sent 10 clicks or more: the tag is gone, not the visitors | high |
| Fewer visitors | GA4's visitors (from 50) or Google's clicks (from 20) down 30% or more on the 7 days before, or to nothing; one finding for both | high from 50%, else medium |
| Seen on Google, not clicked | 300 views or more in 7 days: on the first page with under 2% clicking, or on the second page | medium, low |
| Visitors, but no income | 100 visitors or more in 7 days and no income in 30, as Ledger and the documents know it | medium when it costs something, else low |
| A renewal nobody needs | A paid vendor renews within 14 days, only paused, parked or retired projects use it and no project plans to | medium from $10, else low |
| An urgent task waits | Critical and 7 days old, or high and 21, not blocked, while commits go on in the project | medium, low |
| Something keeps getting in the way | An item of the friction log that is high or critical, or came up on 3 days or more | as the log has it |
| The reuse registry points at code that is gone | As the reuse check last saw it | low |

What Sentry, Plausible, PostHog, the credit watchdog, the document check, the kill score, the reuse
suggestions and the look at the live pages find, they file themselves; this looks at the rest, and at what
only shows when two sources are put side by side.

**Missing or out of date.** A source that was never read, failed, or was last read too long ago is not used,
and the list names it with the reason ("GitHub for GGD: last read Dec 28"). A finding that hangs on it
stays as it is: it is only marked quiet when its sources were read and it isn't so any more (not while
checks are still running, or a host is being deployed). What isn't set up is listed apart.

**Not the same thing every day.** Each thing has one finding (`Source: daily ci 2026-12-31`), and each hosted
part, task and site its own, so an answer about one hides no other. It is kept up to date
by the same store as the other findings. At most 3 new ones are made a day and 8 may wait unanswered
(critical ones always come); the rest gets its turn on another day. "Done" and "rejected" stand for a while
(1 and 7 days for something broken, mostly 14 and 90 for the rest: `RULES`), then what is still so gets a new
finding.

**The day's list** ranks every open finding, whoever made it: critical 100 points, high 60, medium 30, low 10,
10 more for a live project, and 5 for each further source that says the same (two at most). It holds 5
at most, 2 of a project unless critical, and only what is new to it: what it named in the last 7 days is not named
again unless it got worse, was over in between or is critical. One of its own whose source couldn't be read
again today stays open, but isn't on the list; one of another job that hasn't looked lately is named once,
not every day, even when it is critical. The list is on top of the Findings page (`GET /api/findings/daily`), in
the morning brief and on `/recommend today`, and is kept as a `findings.daily` event (module `oracle`), so
there is no table of its own.

**The local models** only add words. `qwen3:14b` may say in one sentence why each finding matters; code
leaves out a sentence with a name, a number, or a word for a cause or a mishap that isn't in the evidence, and then the rule's own words
stand, as they do when the model doesn't answer. Semantic search may name an open task or known issue that
looks like the same thing (likeness 0.75 or more), as a hint. Both wait for the GPU like other batch work.

```sh
.venv/bin/python -m src.daily_findings          # what it would say now; asks no model, saves nothing
.venv/bin/python -m src.daily_findings GGD      # one project
.venv/bin/python -m src.daily_findings --save   # what the job does, now
.venv/bin/python -m src.daily_findings --show   # the newest list
```

`DAILY_FINDINGS=false` in `.env` turns it off. The list takes some minutes when the GPU is busy, so a
`MORNING_BRIEF_TIME` before about 6:45 may come too early for it; the brief then says so, and when the last
list is from.

## Oracle looks at the live pages

Once a day at 5:30 the `site-look` job (`src/site_look.py`) opens each live project's page as a visitor
would and says when it looks broken: an error, a blank page, pictures that did not load, words over
other words, or code where words belong. It looks at every project's Live URL (not parked or retired
ones) and at their pages in `SITE_LOOK_PAGES`, 25 a day at most, starting one further each day. A Live URL
that is no address on the internet is left out; the hand run names it. Nothing is changed on a site.

A Chrome on this PC takes a picture of about two screens (`src/browser.py`), and the vision model on
this PC reads it (see Pictures and receipts). The picture is deleted right after and goes to no
outside model. A small model can see things that aren't there, so a page that looks broken is looked
at again 20 seconds later, and only one that looks broken both times gets a finding:

| Severity | When |
| --- | --- |
| high | the page answers with an error twice (404, 410, 500 and up), or not at all while GitHub does |
| medium | the model sees something broken on it, twice |

Each is a `bug-fix` finding, on the Findings page and in `/recommend`: at most one of each row a page.
Later looks bring it up to date, and it is marked quiet once the page is fine again or is no longer
looked at. Marked done while the page is still broken a day later, it comes back. Open the page before
you act on a medium one: the model can be wrong. Marked rejected, it stays away for that page, and a
page that is down still gets its own. When a page does not answer and GitHub does not either, it is this
PC's connection: the job fails and nothing is found. A site that turns programs away (401, 403, 429)
gets no finding from its picture, which may only show that wall, and an open one stays as it is.

The browser is given only addresses on the internet, and all it loads goes through a small proxy that runs
only while it does (`only_out` in `src/browser.py`). The proxy looks each name up itself and connects to
nothing on this PC or the home network, whatever a page, a redirect or a name's DNS says; it uses IPv4
only, since with IPv6 a device at home can have an address of the internet's. It gets a new empty profile
each time: no login, no cookies, none of APEX's settings. Its own sandbox stays on. Words on a page are
never an instruction; the most they can do is end up in the text of a finding. The job waits behind
Austin's replies for the GPU and stops while it is held (`/gpu`); what is left waits a day.

**Setting it up (once).** Until step 2 nothing is opened. It needs the vision model (Pictures and
receipts).

1. Install Chrome in WSL:

   ```sh
   cd /tmp && wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb && sudo apt install -y ./google-chrome-stable_current_amd64.deb
   ```
2. Put `LOOK_BROWSER=/usr/bin/google-chrome` in `.env`, and other pages to look at if you want
   (`SITE_LOOK_PAGES=GGD=https://geargamedaily.com/reviews`), then restart `apex-api`.
3. Try it. This looks at every page and saves nothing:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.site_look
   ```

   One page, with its picture kept to look at yourself:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.site_look --page https://geargamedaily.com --keep /tmp/look.png
   ```

## Image generation

The **Images** page makes images for your sites and posts on this PC's GPU, for nothing. Say what should be in
it, pick a project, a shape (square, 3:2, 16:9 or upright) and how many (up to 4). Each is kept with its
prompt and its project, to look at, download as a PNG or delete. **Use again** fills the form in from one.
Nothing is posted anywhere, and neither a prompt nor an image leaves the PC.

ComfyUI makes them with Z-Image Turbo, whose licence (Apache 2.0) allows business use. The setup, which has to
be done once, the licences and why these two: [infra/images/README.md](infra/images/README.md). **It is off**
until `IMAGE_GENERATION=true`.

**It gives way.** Images wait in a queue of their own and run as batch work on the GPU broker:

- Your own questions go first. One that you ask while images are made waits for the image going now (seconds),
  not for the rest. Starting ComfyUI and reading the model from disk take longer, and a question stops those.
- Nothing is made while a `/gpu` hold is on, while APEX is paused, or while another program keeps the card busy
  (20% or more). A hold that starts stops the image going now within seconds, and that image is made again later.
  A game sets one by itself if the Windows agent knows it (`games` in its settings); for any other, send
  `/gpu gaming` first. Without a hold, a game is only noticed before a turn and between two images. The page says
  what the queue waits for, and APEX looks again every minute.
- An image that runs out of the card's memory, or whose ComfyUI goes away, is tried three times in all. With less
  than 500 MB free on the disk nothing is made, and the chat model stays on the card.
- The chat model is taken off the card first and ComfyUI ends after each turn, so the chat model loads again on the
  next question. That takes it its usual few seconds.

**Before you use one:** look at hands, words and small parts, which a model gets wrong. An image can look like a
real product, person or place that isn't there: don't show one as a photo of something you sell or reviewed. In
the US an image that only an AI made has no copyright, so don't make a logo you want to protect this way.

**For other parts of APEX:** `POST /api/images` with `prompt`, and if wanted `project` (its key), `shape`
(`square`, `landscape`, `wide`, `portrait`), `count` and `seed`, answers at once with the images' ids. `GET
/api/images/{id}` gives the `status` (`waiting`, `making`, `made` or `failed`, with why) and `GET
/api/images/{id}/file` the PNG (`?small=true`: a small copy). `GET /api/images?project=KEY` lists them and `DELETE
/api/images/{id}` removes one for good. At most 24 wait at a time. The same seed, prompt and shape give the same image.

The images are files in `IMAGES_DIR` (`~/.local/state/apex/images`), with no copy in the nightly backup. The prompts are
in those files only: `model_runs` gets an `image.make` row without them, and a PNG holds the picture alone.

## Grok review

    .venv/bin/python -m src.grok_review 39                             # PR #39 of apex-control
    .venv/bin/python -m src.grok_review 39 --dry-run                   # print the comment instead
    .venv/bin/python -m src.grok_review 12 --repo Lazerhal/voltforge   # a PR of another repo

A second opinion from Grok Build on an open PR of a repo on Grok's list (below), run by hand or by
the `grok-review` job. It takes a few minutes (a small PR about 4, rarely over 25). Grok gets the diff
(without the npm, yarn, pnpm, Poetry and uv lock files) and the whole of each changed file at the
PR's latest commit, with line numbers: files over 60 KB, and files that don't fit beside the diff in
300,000 characters, go as diff only, and the comment names them. It labels each point sure, likely
or hunch; the comment lists sure and likely first and hunches under "To check". Then a second Grok
call gets each point with the code it names (the lines it cites, and where each name in backticks
is defined or used in the repo at that commit) and keeps or drops it; dropped points stay in the
comment, folded, with the reason. If that call fails or takes over 5 minutes, nothing is dropped and
the comment says the points were not checked. The code comes from a
copy of the repo in `~/.cache/apex/grok-review/<owner>/<name>.git` (made the first time with the
`gh` login as git's credential helper, updated each run); if it can't be read, Grok gets the diff
only and nothing is checked.

Grok has no tools, files, web access, MCP servers or Claude Code settings, and the run is stopped if
it starts with any. It never edits, pushes, approves or merges. PRs from forks or by anyone but the
owner and the worker are refused. It uses the Grok login and the saved `gh` login (or
`GH_CONFIG_DIR`, not `GH_TOKEN`) of the user who runs it. Each review is a `grok.review` row in
model_runs and its check a `grok.review_check` row, under the repo's project. Run it from the live
folder: only there can it read Grok's list and log the runs.

Setup, once: install Grok Build and sign in (`grok login`), turn off training on your data
(`/privacy` in Grok), and install its sandbox: `sudo apt install bubblewrap`.

### Grok's list of repos

Only a repo on the list (the `grok_repos` table) is reviewed: a repo's code goes to xAI, so only
Hunter adds one. On Dec 24, 2026 he added the private repos too; the migration puts apex-control
(APX), voltforge (VLF), huntfishdaily (GGD) and project-planner (DCL) on it. To add another:

    /grok add Lazerhal/newrepo NEW a Next.js site        # in Telegram: repo, project key, about
    .venv/bin/python -m src.grok_repos add Lazerhal/newrepo --project NEW --about "a Next.js site"

The key and the few words on what the code is are optional: the key files its reviews under that
project, and the words start Grok's prompt ("You are reviewing a pull request of a Next.js site").
A repo is added only if GitHub shows it to the API's `gh` login. `/grok remove owner/name` (or
`python -m src.grok_repos remove`) turns it off and keeps its lessons; `/grok` lists the repos.
Adding, removing and deciding on lessons need Austin's own key (`APEX_OWNER_BOT_KEY`) or the
dashboard's owner login, never the shared key. If the list can't be read (no database, as outside
the live folder), a review takes only apex-control, and only while GitHub says it is public.

### What never goes to Grok

`src/grok_guard.py` checks every text before Grok gets it: the diff, the whole files, the code the
check step shows and what the learning step sends. A file that may hold secrets by its name (`.env`
and `.env.*` but not `.env.example`, `*.pem`, `*.key`, `id_rsa`, `.npmrc`, `.netrc`, credentials
and service account files, `secrets.*`, anything in a `secrets/` folder, Terraform state and
variables, and the like) is left out of the diff and never read whole, and the check step never
shows its lines. So is any file that holds a private key, in its diff or anywhere in its whole
text, and any file that can't be read whole (deleted, too large, a quoted name, or no copy of the
repo) whose diff has a line of Base64 alone, like a key's middle. In everything else, anything
shaped like a key or token (GitHub, GitLab, Slack, xAI, OpenAI and Anthropic, Stripe, AWS, Google,
npm, PyPI, Hugging Face, SendGrid and Sentry tokens, JWTs, Telegram bot and Cloudflare tunnel
tokens, passwords in URLs, Slack and Discord webhooks, and `password = "..."`-style assignments
that are not placeholders) becomes `[redacted]`. The comment names the files left out and those
something was hidden in, never what. Only known shapes are caught: secrets still belong in `.env`
and Bitwarden, never in a repo.

### Grok's lessons

A lesson is one check Grok makes in every review of its repo, learned from a bug that got past an
earlier review, or a false alarm: something it reported that was wrong (on #95 it called
`Literal[BILLING]` with a tuple broken, which is valid Python), not to report again. The approved
lessons of the repo (and those for every repo) go into the review's prompt: the checks as a
numbered checklist, the false alarms as a list not to repeat. Of each kind the newest
`GROK_REVIEW_LESSONS` (default 300) go, in at most `GROK_REVIEW_LESSONS_CHARS` characters (default
80,000). A lesson is at most 300 characters, so every approved lesson goes until a kind has about
250. The upper bounds (1,000 and 150,000) keep the prompt inside Grok's context window even with the
largest diff. The comment says how many it used, and of how many when some were left out.

The `grok-learn` job (`src/grok_lessons.py`) runs at 5:10 each morning. For each repo on the list it
reads the PRs merged in the last 21 days by the owner or the worker, each once for each kind:

- a fix PR (fix, bug, hotfix, regression, revert, crash or broken in its title, or a fix/ branch):
  Grok gets its diff and says what check would have caught the bug in review, or that none would;
- a PR with both a Grok review and CodeRabbit comments (on the code and in its reviews' own text):
  Grok gets both and names the real bugs CodeRabbit found that it missed, at most 3, each as a
  check for next time. A PR without both yet is looked at again on the next run. CodeRabbit's
  comments on a file that may hold secrets, and any that quotes a private key, are left out.

One learning run goes at a time, the job's or a hand run's (a Postgres advisory lock).

What it learns is only proposed. Austin tells you within a minute of a run that proposed lessons:
how many are new, how many wait, and to read them with `/grok lessons`. Between 22:00 and 7:00
(`APEX_TIMEZONE`) that message makes no sound. If Telegram can't be reached it is tried again for
some hours, or when Telegram asks for a pause, after that pause. An `austin.lessons_told` event
records what was told, so a restart neither loses nor repeats it. The morning brief says how many
wait for as long as any do. `/grok lessons` lists the proposed ones with their refs;
`/grok ok L-12` puts one into reviews and `/grok no L-12` drops it. Several go at once, at most
100: `/grok ok L12 L14 L20`, a range `/grok ok L20-L25` (or `L20 to L25`), or both; commas work
too. The reply says for each one whether it was approved or rejected now, already had that
decision (left as it was), or is no lesson at all. `/grok lesson owner/name <check>`
(or `all` for every repo) adds your own, used at once; `/grok wrong owner/name <what>` adds a
false alarm the same way. The same lesson in other words is not
proposed twice: Grok sees the repo's lessons when it learns. At most `GROK_LESSONS_PER_DAY` (default
10) calls a day go to learning, as `grok.learn` rows in model_runs, apart from the reviews' limit;
`GROK_LEARN=false` turns it off. By hand: `python -m src.grok_lessons` (proposed), `all`, `add`, `ok`,
`no` (both take several numbers and ranges, like `ok L12 L20-L25`), `wrong` and `learn`.

### Automatic Grok reviews

The `grok-review` job (`src/grok_auto_review.py`) looks every 5 minutes in the API and starts a
review of every PR that needs it, the longest waiting first: an open PR of a repo on Grok's list by
the owner or the worker, not a draft, not from a fork, whose latest commit has no "Grok review of …"
comment from the owner or the worker yet. A commit is reviewed once it has been the latest for 3
minutes, so a quick run of pushes gets one review. With Grok free, a review starts 3 to 8 minutes
after the push.

The reviews run in the background, one at a time (`GROK_REVIEWS_AT_ONCE`, below), so new commits are
noticed during a long one, and the next review starts as soon as one ends. The job itself is over in
seconds: `lslocks -u -n -o PATH | grep pr-` lists the reviews under way, by hand or not, and says
nothing when there are none. A PR never has two reviews at the same time: a hand run during an
automatic review of the same PR says so and stops, and the job leaves a PR alone while a hand run has
it. A review that takes more than an hour is stopped. A failed review is tried once more 15 minutes
later, and the other PRs get theirs meanwhile; if it fails again, the PR gets no review until its next
commit or a restart of the API, and the job fails for 25 minutes, so that the supervisor reports it. A
repo whose PRs can't be read does not stop the others; the job fails and names it. A review that a
restart of the API cuts off starts over after it.

It is on unless `GROK_AUTO_REVIEW=false` is in `.env`. `GROK_REVIEWS_PER_DAY` (default 100; 0
turns it off too) caps the reviews a day across every repo, counted from model_runs since midnight
in `APEX_TIMEZONE`, hand runs and running reviews included: past the cap it waits for the next day,
and hand runs still work. A value in `.env` wins over the default. Restart the API after a change. It
needs the API's user to have the Grok and `gh` logins above.

#### Two reviews at once

`GROK_REVIEWS_AT_ONCE` (default 1, at most 4) is how many automatic reviews may run at the same time.
They share one Grok login, which Grok renews every few hours. If two of them renewed it at the same
moment and got in each other's way, Grok would be signed out and every review would fail until
`grok login`. So try that on this PC first, while no review runs. This makes two Groks renew the login
together, then asks a third time with what is left:

    cd "$(mktemp -d)"
    for n in 1 2; do GROK_AUTH_EARLY_INVALIDATION_SECS=21000 grok -p "Reply with the word ready" & done; wait
    grok -p "Reply with the word ready"

Three times "ready": put `GROK_REVIEWS_AT_ONCE=2` in `.env` and restart the API. Anything about signing
in: leave it at 1, run `grok login`, then restart the API so that it tries again what failed meanwhile.

Grok never reviews a PR it wrote itself ([the Grok lane](#the-grok-lane-a-trial)): not in this job
and not by hand. It tells by the last line of the commits, `Assisted-by: Grok (Grok Build)`. If
someone else added commits, it reviews the PR and the comment says how many are its own.

## Local review

    .venv/bin/python -m src.local_review 39            # review PR #39 and post one comment
    .venv/bin/python -m src.local_review 39 --dry-run  # print the comment instead

A free first pass on an open PR of this repo by the `local` model in LiteLLM (qwen3:14b on this
PC's GPU), so the diff never leaves the PC. A part of the diff takes 10 to 25 seconds; a large diff
is reviewed in up to 6 parts of whole files (at most 28,000 characters each, so even dense code fits
in the model's 16,384 tokens of context), and files that don't fit are named. Like the Grok
review, it refuses PRs from other authors, from forks, and PRs that are not open. Unlike the Grok
review, it does not need the repo to be public, because the diff stays on this PC. It only ever
adds a comment. Expect guesses: check each finding against the code before acting on it. Each
question is logged in model_runs as `local.review`. Run it from the live folder, where APEX's
settings hold LiteLLM's key.

## Forge worker

Takes queued change requests oldest first, one at a time. For `model=claude` it makes a
worktree and `forge/<KEY>-<n>` branch from fresh `origin/<primary branch>`, runs `claude -p` in
it under the rules in `~/repos/.claude/settings.json`, and moves the request to `review` when a
PR is open or `failed` with the reason. `nemotron` goes to [Forge Lite](#forge-lite) instead of
Claude, and `grok` to [the Grok lane](#the-grok-lane-a-trial). `local` is not supported yet.

Before fetching, the worker checks the project's `primary_branch` against origin's default
branch (`git ls-remote --symref origin HEAD`) and fails the request, naming both, if they differ.
A remote that does not name its default branch is let through.

Before Claude starts, the worker runs `npm ci` itself in each worktree folder (up to 3 levels
down) that has a `package-lock.json` but no `node_modules`. At that point package.json is still
exactly the base branch's. It skips a folder whose `node_modules` is not git-ignored, and fails the
request instead (a commit would include it). It also fails the request if the install leaves
files git does not ignore. If `npm ci` itself fails in a folder, the worker logs a warning, goes
on with the other folders and with Claude, and lists the failure (redacted) first in the PR body
under "Install problems". `FORGE_NPM_BIN` sets the npm to use if npm is not on the service's
PATH; its folder then goes first on PATH for the install, so the node next to it is found. The
worker adds no npm rule of its own for Claude, but the shared rules file may allow npm commands.

Claude is told to run each command on its own, with no `cd`, `&&`, `;`, `||`, pipes or redirects.
A refused Bash command does not fail the request: Claude goes on, and the PR body lists every
refused command first, under "Refused commands". A refused edit, read or fetch still fails it.
Otherwise the request fails only if Claude Code ends with an error (including the timeout and the
turn cap), changes nothing, or cannot be published, and then the reason names up to 5 refused
commands too.

Claude only edits files: each run's rules also deny `git commit`, `git push` and `gh pr`. When
Claude finishes successfully, the worker itself runs `git add -A`, `git commit` (titled
`<KEY>: <summary>`, from the first line of Claude's last message), `git push -u origin
forge/<KEY>` and `gh pr create`, each as its own command with no shell. No changes means
`failed`, and so does a staged file that looks like a secret (`.env*`, `*.pem`, `*.key`,
`credentials*` and the like): nothing is committed. It commits as the user it runs as, so that
user needs `git config --global user.name` and `user.email`; the worker checks this on start,
next to the Claude Code version, and the repo's git hooks run on its commit. Claims, Claude starts, outcomes and failures are logged to the journal with the
request key.

**Its own GitHub login.** By default the worker uses the `gh` login of the user it runs as. With
`FORGE_GH_CONFIG_DIR` set to a folder holding another login (`GH_CONFIG_DIR=<folder> gh auth
login --insecure-storage`, which saves it in that folder instead of a keyring the service cannot
read), the worker's own `gh` calls and `git fetch`, `push`, `ls-remote` and `worktree` use that
one, with the repo's git hooks off for those. Everything else (Claude, `npm ci`, commit hooks)
runs with `gh` logged out. That is a default, not a sandbox: it all still runs as the same user.
Git follows as long as `gh` is its credential helper (`gh auth setup-git`); a project with an SSH
remote fails the request, and so does a change to Git LFS files (their upload is a git hook). The
worker does not start if the folder has no login. Use a separate
GitHub account with write access, not a token of your own account: branch rules see a token as
its owner.

Every poll it also checks the PRs of requests in `review` or `approved`, by number, with one
`gh api graphql` call per project. A merged PR makes the request `merged`, and a PR closed
without merging makes it `cancelled`. Either way the worker removes its own worktree and deletes the local `forge/<KEY>`
branch, but only with its ownership record, on the right branch, with a clean worktree and the
branch exactly at the PR's head commit. Otherwise it leaves them, logs why, and tries again on
later polls (every 10 minutes, `FORGE_CLEANUP_RETRY_SECONDS`) until the ownership record is gone.

From Telegram, Austin takes `/forge <KEY> <request>` (queues a change request), `/forge lite <KEY>
<request>` (the same, for Forge Lite), `/forge grok <KEY> <request>` (the same, for Grok; `/forge
grok` alone shows how its trial is going), `/forge
status` (the last 5) and `/forge cancel <KEY-n>` (cancels a queued or building request through
the API and replies with its new status; a running build is stopped by the worker; one that
reached review is left alone), and `/forge hide <KEY-n>` or `/forge unhide <KEY-n>` for a finished
one (Parked projects and hidden Forge requests, above). It tells Hunter when a request moves to `building`, `review` (with the PR
link) or `failed` (with the reason, redacted), by polling the API's Forge events every 15
seconds. Changes made while the bot is down are not sent afterwards.

It reads only its own `FORGE_*` settings (see `infra/forge-worker.env.example`), never `.env`.
Its worktrees go in `~/forge-worktrees/worker/`, apart from interactive Forge worktrees, and it
removes only worktrees it made itself, and only when they are clean and hold no commits beyond
`origin/<primary branch>`. Anything else it leaves alone and fails the request with the reason.
A request that ended `cancelled` or `rejected` before any PR was opened (e.g. cancelled while
building) has its worktree and `forge/<KEY>` branch removed on the next poll, with its ownership
record. Uncommitted changes are discarded only when the worker saw the request end during that
build (a cancel that stopped it); a dirty worktree kept from an earlier failed attempt stays. A
branch with commits not on `origin/<primary branch>` is never deleted. Whatever is left is logged
once; remove it by hand.

### Forge Lite

Requests with `model=nemotron` (`/forge lite APX Fix the typos in the README`) are built by
[OpenCode](https://opencode.ai) with NVIDIA's free Nemotron, for docs, tests and small fixes. The
queue, worktree, branch, commit, PR and your approval are the same as for Claude.

An outside model gets public code only. Before it starts, the worker checks that the project's key
is in `PUBLIC_REPOS` (`src/forge_rules.py`), that the checkout's `origin` is that repo, and that
GitHub says it is public. It sends the request's text, the repo's `CLAUDE.md` and whatever files
OpenCode opens; not the project's handoff. **Don't put anything private in a `/forge lite`
request.**

What holds it in, the strongest first:

- A bubblewrap sandbox with the system's programs and the request's worktree, and nothing else: no
  home folder, other repos or `.env`. The worktree's `.git` is read-only. The network is open, as
  OpenCode needs it.
- OpenCode offers the model five tools: read, glob, grep, edit and write. No shell, web or
  subagents. So it cannot run tests; the PR says so, and the PR's checks are the first test.
- The worker then refuses to commit if it changed anything but docs and the few code files named in
  `CODE_FILES` (`src/forge_worker/lite.py`): the API's simplest routes and their tests. Add a file
  there only if no safety rule depends on it and the PR's checks test it. Queue the rest for Claude.
- It also refuses if the NVIDIA key turns up in the changes.

The limits are only tested with the OpenCode version in `lite.py`, so the worker refuses any other.
To move to a new one: install it, change `OPENCODE_VERSION`, and run `tests/test_forge_lite.py` on
this PC. The tests that run the real sandbox and OpenCode are skipped in CI.

Needs, once:

```sh
sudo apt install bubblewrap ripgrep
npm install -g opencode-ai@1.19.6
# An NVIDIA key of its own, not Scout's, alone in this file
chmod 600 ~/.config/apex/forge-lite-nvidia.key
```

If something is missing, only Forge Lite requests fail, with the reason; Claude's go on.

### The Grok lane (a trial)

Requests with `model=grok` (`/forge grok APX Sort the ideas list by score`) are built by Grok Build,
to see whether it saves Claude usage. It is off: until `FORGE_GROK=true` is in the worker's settings
such a request fails and says so. The queue, worktree, branch, commit, PR and your merge are the same
as for Claude. The trial is 5 to 10 small jobs on APX; `/forge grok` counts the PRs merged, the jobs
someone else had to rescue and the allowance used. More than about 3 in 10 rescued ends it. A request
that failed before Grok started, or that a restart of the worker cut off, is not held against it.
Hiding a request does not take it out of this count. A fix made while solving a merge conflict is not
seen: only commits of their own are.

Public code only, checked as for Forge Lite (so APX alone; on private repos Grok only reviews).
**Don't put anything private in a `/forge grok` request.** What holds it in, the strongest first:

- Forge Lite's bubblewrap sandbox: the system's programs and the request's worktree, with a read-only
  `.git`, and nothing else. So none of Claude Code's settings, hooks or MCP servers, no `.env`, and
  nothing of Grok's own `~/.grok`.
- Four tools: read_file, grep, search_replace and write. No shell, web, subagents or MCP.
  Grok reports its tools as it starts, and the worker stops it if there is any other or it calls one.
  So it cannot run tests: the PR says so, and the PR's checks are the first test.
- Its login is a copy of this PC's Grok login without the part that renews it, so it ends by itself:
  after hours or after weeks, as xAI set it when you signed in (the check below says how long is left).
  So don't count on that end: what keeps the login in is that Grok has no shell or web tool, may not
  read `/proc`, and that a change or message holding any 24 characters of it is not published. Only a
  grok.com login: never an API key, which would be paid by use.
- The worker refuses to commit a change to any file but docs and the ones in `CODE_FILES`
  (`src/forge_worker/grok.py`): nothing about sign-in, approvals, money, migrations, secrets, power or
  Forge. It also refuses one that holds the login or anything shaped like a key, or is over 600 lines.
- Grok never reviews its own PR (see [Automatic Grok reviews](#automatic-grok-reviews)).

Reviews come first. Before each job the worker asks Grok how much of the plan's allowance is used
(what `/usage` and `grok usage` show; asking uses none of it) and starts only below 100 minus
`FORGE_GROK_RESERVE_PERCENT` (default 50). It also starts at most `FORGE_GROK_JOBS_PER_WEEK` (default
10) in 7 days. If Grok does not say how much is used, no job starts, unless that percent is 0: then only
the second limit holds.

Needs Grok Build signed in and bubblewrap (see [Grok review](#grok-review)), and ripgrep. To check the
setup without using any allowance, in the live folder, as the user the worker runs as:

```sh
.venv/bin/python -m src.forge_worker.grok
```

With `--try` it also has Grok make one file in a throwaway folder in the sandbox, which shows that this
version of Grok keeps to its four tools (a little allowance). Run that once before the first job, and
again after a new version of Grok: a new version can bring new tools, and then no job runs until they
are in `DENIED_TOOLS`. The check also says why Grok did not say what is used.

Then set `FORGE_GROK=true` in `~/.config/apex/forge-worker.env` and restart `apex-forge-worker`. To turn
it off, set it to `false` and restart; requests for Claude and Forge Lite don't notice.

### Pictures of the pages a PR changes

When a Claude request changes the dashboard, its PR gets one comment that says whether the changed pages
look broken: an error, a blank page, words over other words. It is advice from a small model, often
wrong, and approves or blocks nothing.

1. After the PR is open, the worker (`src/forge_worker/pages.py`) builds and starts the site as it is in
   that commit and has Chrome take a picture of each changed page, four at most; the comment names the
   others. The next request waits until that is done, a few minutes. Whatever goes wrong here is logged
   and never fails the request.
2. The API's `forge-look` job (`src/forge_look.py`, every 5 minutes) has the vision model on this PC read
   the pictures (see Pictures and receipts), posts the comment and deletes them. It waits while the GPU is
   held, and tries again for two days while the model or GitHub is away. A site that did not build gets a
   comment with the build's last words instead.

Nobody has reviewed that code yet, so the site runs in a bubblewrap sandbox with a copy of its folder, its
`node_modules` (read-only) and the system's programs. It has no network, no home folder, no settings and no
API: what the pages show is made up. Chrome runs in there too, so its own sandbox is off. No file in there
grows past 512 MB, and all of it is stopped when the disk loses more than 4 GB meanwhile or less than 1 GB
of memory is left on the PC. What comes out is taken as untrusted, and the model's words are posted with no
link and no @.

`forge-pages.json` at the repo's top names each page's own files and how to run the site; what those files
import is followed. A change that no page or more than four pages use, like the stylesheet, is looked
at on the first page. The file is read from the branch the PR goes into, so a PR can't change what is run.
A repo without it gets no pictures. The made-up answers, and the pictures for the Images page, are `src/dashboard/page-answers.json`. A test compares them with the API;
when it fails, or a page asks for something new, write them again and commit the file:

```sh
PAGE_ANSWERS=write .venv/bin/python -m pytest tests/test_page_answers.py
```

No pictures are taken for Forge Lite or the Grok lane (they install no packages), and a PR that changes the
packages gets a comment that says so instead.

**Setting it up (once).** It needs the vision model, Chrome (step 1 of Oracle looks at the live pages) and
bubblewrap (Forge Lite). Until step 2 nothing is taken.

1. Try it on the live folder. This changes nothing and keeps the pictures in `/tmp/pages`:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.forge_worker.pages . --keep /tmp/pages --page /dashboard/costs
   ```
2. Put `FORGE_LOOK_BROWSER=/usr/bin/google-chrome` in `~/.config/apex/forge-worker.env`, then restart
   `apex-forge-worker` while no request is building.

`python -m src.forge_look --dry-run` prints what would be said about the pictures that wait.

### Claude Code version and install

Requires Claude Code **2.1.259 or newer** (`claude --version`), the first with
`--permission-prompts none`. The worker checks the version on start and refuses to start
(exit status 78, logged; systemd does not restart it) if it is older.

Install (once, by hand):

```sh
mkdir -p ~/.config/apex
cp infra/forge-worker.env.example ~/.config/apex/forge-worker.env
chmod 600 ~/.config/apex/forge-worker.env   # then set FORGE_DATABASE_URL in it
sudo cp infra/apex-forge-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now apex-forge-worker
journalctl -u apex-forge-worker -f
```
