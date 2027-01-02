from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings
from functools import lru_cache
from urllib.parse import urlsplit
import ipaddress
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import os
import re

from src.forge_rules import PROJECT_KEY_PATTERN

MIN_SECRET_LENGTH = 32
# How long a context pack may be (SCRIBE_PACK_TOKENS and context_pack --tokens)
PACK_TOKENS_LEAST, PACK_TOKENS_MOST = 10_000, 1_000_000


WSL_NIC = "eth0"  # WSL's own virtual network card: its gateway is the Windows host


def agent_host_is_local(hostname: str | None) -> bool:
    """Whether MORPHEUS_URL's host is this PC: localhost, a loopback address, or the Windows
    host as WSL's own card sees it now. Checked at startup and again before every call, since
    the gateway can change (NAT addresses move when Windows restarts)."""
    if hostname == "localhost":
        return True
    try:
        host = ipaddress.ip_address(hostname or "")
    except ValueError:
        return False
    return host.is_loopback or host == default_gateway()


def agent_host_could_be_local(hostname: str | None) -> bool:
    """Whether MORPHEUS_URL's host can ever be this PC: localhost, a loopback address, or a
    private IPv4 address (where WSL's NAT gateway, the Windows host, always is). Checked when
    the settings load. Whether it is this PC now is agent_host_is_local, checked before every
    call: a gateway that moved after a restart must not stop APEX from starting."""
    if hostname == "localhost":
        return True
    try:
        host = ipaddress.ip_address(hostname or "")
    except ValueError:
        return False
    return host.is_loopback or (host.version == 4 and host.is_private and not (
        host.is_unspecified or host.is_link_local or host.is_multicast))


def default_gateway(route_file: str = "/proc/net/route", iface: str = WSL_NIC):
    """The IPv4 default gateway on WSL's own network card, or None. Under WSL's NAT networking
    it is the Windows host (MORPHEUS_URL may point there). A default route on any other card,
    such as a VPN's, is never taken."""
    try:
        with open(route_file) as f:
            next(f)
            for line in f:
                fields = line.split()
                if len(fields) > 3 and fields[0] == iface and fields[1] == "00000000" \
                        and int(fields[3], 16) & 2:
                    return ipaddress.IPv4Address(int(fields[2], 16).to_bytes(4, "little"))
    except (OSError, ValueError, StopIteration):
        pass
    return None

# What Claude on the web needs (src/connector/web.py): each setting, its form and an example
CONNECTOR_WEB_SETTINGS = (
    ("apex_connector_web_host", r"(?!-)[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63})+", "claude.example.com"),
    ("apex_connector_web_team", r"[a-z0-9-]{1,63}\.cloudflareaccess\.com", "your-team.cloudflareaccess.com"),
    ("apex_connector_web_aud", r"[0-9a-fA-F]{64}", "the AUD tag, 64 letters and digits"),
    ("apex_connector_web_email", r"[^@\s,;*]+@[^@\s,;*]+\.[^@\s,;*]+", "you@example.com, one address"),
)


class Settings(BaseSettings):
    database_url: str
    apex_session_secret: str
    telegram_bot_token: str = ""
    telegram_owner_chat_id: str = ""
    hermes_telegram_bot_token: str = ""
    anthropic_api_key: str = ""
    google_api_key: str = ""
    deepseek_api_key: str = ""
    openai_api_key: str = ""
    github_token: str = ""
    github_username: str = "Lazerhal"
    apex_dashboard_username: str = "hunter"
    apex_dashboard_password_hash: str = ""
    jwt_secret_key: str = Field("", validate_default=True)
    # Shared by the API and the Telegram bot (X-Bot-Auth). Empty turns bot auth off.
    apex_internal_key: str = ""
    # Austin's own key for owner-only calls (approve, confirm, reject, promote, resume, corrected):
    # held by the API and the Telegram bot only, never by other parts. Empty: owner decisions
    # come only from the dashboard
    apex_owner_bot_key: str = ""
    # APEX's own key to the model router (infra/litellm). Without it, model calls fail
    litellm_apex_key: str = ""
    # The key to Hermes (infra/hermes), the same as in its own .env. Without it, Austin can't ask it
    hermes_api_key: str = ""
    scout_searxng_url: str = "http://127.0.0.1:8890"
    # Scout's Grok tier (src/scout/grok.py): /scout live asks Grok Build, with its web and X
    # search, on the Grok login of the user the API runs as. At most this many a day; false or 0:
    # live questions get the usual web search
    scout_grok: bool = True
    scout_grok_per_day: int = Field(20, ge=0)
    # How long Grok may take for one live question, in seconds. X questions run many searches.
    # At least Grok's start wait (START_TIMEOUT in src/grok_review.py, 60), which counts in it
    scout_grok_timeout: int = Field(240, ge=60, le=600)
    # How long one try may take: a slow try is stopped and the question asked again, within
    # scout_grok_timeout in all. At least the start wait too
    scout_grok_try_timeout: int = Field(90, ge=60, le=600)
    # Scout's scans of the live projects (src/scout/scans.py): where their audience is, and what their
    # competitors do, each again after this many days, at most one scan a day. false: only when asked
    scout_scans: bool = True
    scout_scan_days: int = Field(30, ge=7, le=365)
    # Where Scribe keeps each project's documents as files. Not inside a project's repo
    scribe_docs_dir: str = "~/.local/state/apex/docs"
    # Scribe's context packs (src/scribe/context_pack.py): each project's repo in one file for
    # Claude or Grok. Where they go, and about how many tokens one may be
    scribe_packs_dir: str = "~/.local/state/apex/packs"
    scribe_pack_tokens: int = Field(80_000, ge=PACK_TOKENS_LEAST, le=PACK_TOKENS_MOST)
    # A new project's repo from an idea's approved spec (src/scaffold.py): the folder it goes in, and
    # the checkout of apex-project-templates its starter files come from
    scaffold_dir: str = "~/repos"
    scaffold_templates_dir: str = "~/repos/apex-project-templates"
    # The Node that runs Repomix (22 or newer): the one on PATH, or else nvm's newest
    scribe_node_bin: str = "node"
    # The overnight batch (src/night_batch.py): local reviews of open PRs and drafts of missing
    # documents, on the local model only. Off until turned on
    night_batch_enabled: bool = False
    # Tied to Covert mode (src/machine/modes.py): switching the PC to Covert starts it,
    # once for each switch, and a run going while the PC is in Covert stops when it leaves.
    # False: it runs only at its time (1:30), and the mode changes nothing
    night_batch_covert: bool = True
    # Where its drafts go. Never Scribe's folder: a draft is only read in once someone copies it
    night_drafts_dir: str = "~/.local/state/apex/drafts"
    # Oracle's weekly review (src/weekly_review.py): every Monday morning the local model writes up
    # the week for Telegram and the Reports page. false: none
    weekly_review: bool = True
    # The time zone Austin shows times in (/today, /inbox): an IANA name
    apex_timezone: str = "America/Chicago"
    # When Austin sends the morning brief, as HH:MM in APEX_TIMEZONE. Empty: no brief
    morning_brief_time: str = ""
    # Plain-language requests (src/telegram_bot/plain.py): a message that is not a command but
    # reads as one ("what's on my calendar", "add a task to APX: ...") is handled as that command.
    # One that changes something is shown first and done only after the owner says yes. false:
    # every such message goes to Hermes, as before
    plain_language: bool = True
    # When Austin's own rules find no command in a message that looks like a request, ask the local
    # model ("local" in LiteLLM, on this PC) which one it is. false: rules only
    plain_language_model: bool = True
    # Voice memos (src/voice.py): faster-whisper on this PC, from requirements-voice.txt. The model
    # by faster-whisper's name (or a folder holding one). auto: the GPU when it has
    # VOICE_GPU_FREE_GB free, else the processor; cuda or cpu: only that one (cuda still falls
    # back to the processor if the card fails)
    voice_model: str = "large-v3-turbo"
    voice_device: Literal["auto", "cuda", "cpu"] = "auto"
    voice_gpu_free_gb: float = Field(2.0, ge=0, le=64)
    # The memo's language as a code (en). Empty: worked out from each memo
    voice_language: str = "en"
    # Grok reviews of new PR commits of every repo on Grok's list, looked for every 5 minutes
    # (src/grok_auto_review.py, src/grok_repos.py). At most this many a day, hand runs included;
    # 0 or GROK_AUTO_REVIEW=false: none
    grok_auto_review: bool = True
    grok_reviews_per_day: int = Field(100, ge=0)
    # How many of them may run at the same time. They share one Grok login: try two on this PC
    # before setting 2 (README: Two reviews at once)
    grok_reviews_at_once: int = Field(1, ge=1, le=4)
    # Grok's lessons (src/grok_lessons.py): once a day the grok-learn job reads merged fix PRs and
    # CodeRabbit's points on merged PRs, and proposes checks for Hunter to approve. At most this
    # many calls to Grok a day for it, apart from the reviews. false or 0: none
    grok_learn: bool = True
    grok_lessons_per_day: int = Field(10, ge=0)
    # How many approved lessons of each kind (checks, false alarms) go into every Grok review,
    # the newest first, and in how many characters at most of each kind. A lesson is at most 300
    # characters, so the defaults send every approved lesson until there are about 250 of a kind.
    # The upper bounds keep the prompt inside Grok's context window with the largest diff
    # (src/grok_review.py, MAX_DIFF): 300,000 + 2 x 150,000 characters is about 200,000 tokens.
    # 0 lessons: reviews without any
    grok_review_lessons: int = Field(300, ge=0, le=1_000)
    grok_review_lessons_chars: int = Field(80_000, ge=1_000, le=150_000)
    # Sentinel's GitHub ingestor (src/github_ingest.py): every 30 minutes, commits, open PRs and
    # CI of each project's repo, read with the gh login of the user APEX runs as. false: none
    github_ingest: bool = True
    # Sentinel's service ingestors (src/service_ingest): every 30 minutes, the hosting and database
    # status of each project's Railway, Render and Supabase parts, and every 6 hours its Search
    # Console clicks. Read only. Each one reads nothing until its own settings below are set.
    # false: none of them run
    service_ingest: bool = True
    # Railway: each service as KEY=projectId/environmentId/serviceId, comma separated (a key may
    # come more than once), and each project key's Railway project token (Railway's narrowest:
    # one environment of one project) as KEY=token pairs. Empty: Railway is not read
    railway_services: str = ""
    railway_tokens: str = ""
    # Render: each service as KEY=srv-... pairs, comma separated (a key may come more than once),
    # and the API key (Render has no read-only keys). Empty: Render is not read
    render_services: str = ""
    render_api_key: str = ""
    # Supabase: each project as KEY=ref pairs, and a scoped access token (sbp_...) with only
    # Project admin: Read on those projects. Empty: Supabase is not read
    supabase_projects: str = ""
    supabase_access_token: str = ""
    # Search Console: each site as KEY=site pairs, comma separated, the site written as Search
    # Console writes it (sc-domain:example.com or https://example.com/). Read with the Google
    # login of scripts/google_auth.py. Empty: Search Console is not read
    search_console_sites: str = ""
    # GA4: each property as KEY=property ID pairs, comma separated (the number in GA4's Admin,
    # Property details, not the G-... measurement ID). Read with the same Google login. Empty:
    # GA4 is not read
    ga4_properties: str = ""
    # Anthropic API spend (src/service_ingest/anthropic_cost.py): each project's own API keys or
    # workspaces as KEY=apikey_... or KEY=wrkspc_... pairs (the IDs the Claude Console shows, not
    # the keys), and an Admin API key (sk-ant-admin...) to read the organization's cost report.
    # Read every 6 hours; Ledger counts it as the project's paid model spend. Empty: not read
    anthropic_cost_targets: str = ""
    anthropic_admin_key: str = ""
    # Machine readings every minute (src/machine): GPU, CPU, memory and the disks below. false:
    # none are taken. MACHINE_ALERTS=false keeps the readings and sends no alerts
    machine_monitor: bool = True
    machine_alerts: bool = True
    # The fan curve check every 15 minutes and the watch over the cooling every minute
    # (src/machine/fan_check.py, fan_watch.py). They only look and tell. false: neither runs
    fan_check: bool = True
    # The disks to read, as paths, comma separated (e.g. "/,/mnt/f")
    machine_disks: str = "/"
    # The Windows-side agent, Morpheus (windows/morpheus_agent, src/machine/morpheus.py). Its own
    # key: it opens only the readings and the morpheus GPU hold here, and only APEX may call the
    # agent with it. Held by the API and the agent's key file on Windows, nothing else. Empty:
    # APEX takes nothing from the agent and never calls it
    apex_morpheus_key: str = ""
    # Where the agent listens, as APEX in WSL reaches it
    morpheus_url: str = "http://127.0.0.1:8766"
    # The GPU broker (src/gpu_broker.py): one queue for every job on this PC's GPU, paused by /gpu
    # holds. False: local model calls run at once, as before
    gpu_broker: bool = True
    # Semantic search (src/semantic): every hour what is new or changed is indexed with a local
    # model, once APEX's Postgres has pgvector. false: nothing is indexed and a search is refused
    semantic_search: bool = True
    # The nightly GPU backlog (src/gpu_backlog): while nothing else wants the GPU at night, semantic
    # search's index is brought up to date and sample jobs show how well the models on this PC do
    # APEX's kinds of work. false: none of it
    gpu_backlog: bool = True
    # Its hours in APEX_TIMEZONE, as first-last (24 hours): 1-6 is from 1:00 until 6:00
    gpu_backlog_hours: str = "1-6"
    # Whether it also asks a paid Claude model the sample jobs, to compare with. Off until turned on.
    # It never spends more than this many US dollars a night, and in all. Its key in LiteLLM has a
    # budget of its own, $2 (infra/litellm/app/keys.py): past that, raise both
    gpu_backlog_claude: bool = False
    gpu_backlog_claude_night_usd: float = Field(0.50, ge=0, le=5, allow_inf_nan=False)
    gpu_backlog_claude_total_usd: float = Field(2, ge=0, le=25, allow_inf_nan=False)
    # The key to that model in LiteLLM (infra/litellm), which opens nothing else
    litellm_claude_key: str = ""
    # Image generation (src/images.py): images for the projects' sites and posts, made on this PC's GPU by
    # ComfyUI (infra/images). Off until that is set up
    image_generation: bool = False
    # Where they are kept, each with its prompt and its project
    images_dir: str = "~/.local/state/apex/images"
    # The Chrome that takes pictures of web pages (src/browser.py), as a path. Empty: Oracle doesn't
    # look at the live pages (src/site_look.py)
    look_browser: str = ""
    # Pages to look at beside each project's Live URL: KEY=https://example.com/page, comma separated
    site_look_pages: str = ""
    # Where the Forge worker leaves its pictures of the pages a PR changes, for src/forge_look.py:
    # .pictures under its FORGE_WORKTREE_ROOT
    forge_pictures_dir: str = "~/forge-worktrees/worker/.pictures"
    # Sentinel restarts a stuck APEX service itself (src/sentinel.py). Off until the polkit rule
    # is in place and `python -m src.sentinel drill` has passed
    sentinel_restart: bool = False
    # The UPS watch and its safe-shutdown flow (src/machine/power.py). Where the UPS's state
    # comes from: "off" (nothing is watched), "morpheus" (the Windows agent's ups.* readings:
    # the UPS on USB to Windows, which sees it as a battery), "nut" (a NUT upsd) or "apcupsd"
    # (apcupsd's network server). nut and apcupsd are read on UPS_HOST:UPS_PORT, this PC only
    ups_source: Literal["off", "morpheus", "nut", "apcupsd"] = "off"
    ups_host: str = "127.0.0.1"
    # 0: the daemon's own port (NUT 3493, apcupsd 3551)
    ups_port: int = Field(0, ge=0, le=65535)
    # NUT's name for the UPS (upsc's <name>@host)
    ups_name: str = "ups"
    # Whether a power loss shuts the PC down. Off: APEX logs and tells Hunter, and nothing else.
    # On after `python -m src.machine.power drill` has passed
    ups_shutdown: bool = False
    # How long Hunter has to cancel (/ups cancel) after mains goes, before the flow starts
    ups_cancel_minutes: int = Field(5, ge=1, le=60)
    # Battery this low starts the flow at once, cancelled or not (0 turns either off)
    ups_critical_charge_pct: int = Field(30, ge=0, le=95)
    ups_critical_runtime_min: int = Field(8, ge=0, le=120)
    # The docker compose projects the flow stops before the PC goes down, comma separated, and
    # starts again once APEX is back. Never APEX's own Postgres: APEX needs it until the end
    ups_stop_projects: str = "hermes,langfuse,litellm,searxng"
    # Where the flow notes which containers it stopped, to start them again after the restart
    ups_state_dir: str = "~/.local/state/apex/ups"
    # Ledger's income (src/ledger), read only, every hour. Each project's own Stripe key, as
    # KEY=key pairs, comma separated (e.g. "DCL=rk_live_..."): restricted keys only (rk_), with
    # nothing but Balance transactions: Read. Empty: Stripe is not read
    ledger_stripe_keys: str = ""
    # Gumroad's access token (view_sales scope). Empty: Gumroad is not read
    ledger_gumroad_token: str = ""
    # Which project each Gumroad product belongs to, as product_id=KEY pairs, comma separated.
    # A product not listed counts as shared income
    ledger_gumroad_products: str = ""
    # Claude Code's token use (src/ledger/claude_tokens.py), from two sources. Its session logs:
    # the folders they are in, comma separated. Empty: ~/.claude/projects,
    # ~/.config/claude/projects and CLAUDE_CONFIG_DIR's projects folder, those that exist.
    # "off": the logs are not read
    claude_usage_logs: str = ""
    # Where the Forge worker makes its worktrees, as its FORGE_WORKTREE_ROOT: a session there is
    # the worker's. Empty: ~/forge-worktrees/worker, the worker's default
    claude_usage_worker_root: str = ""
    # Its OpenTelemetry metrics: the key every Claude Code launch on this PC sends them with
    # (OTEL_EXPORTER_OTLP_HEADERS), a key of its own. It opens only the metrics route. Empty:
    # the route is off and nothing is taken in
    apex_claude_otel_key: str = ""
    # The credit watchdog (src/ledger/watchdog.py): every hour, each project's paid model spend of
    # the last 30 days against its budget, with a finding at 50, 80 and 100% of it and a Telegram
    # message from 80%. false: no findings or messages (the Costs page still shows the figures)
    credit_watchdog: bool = True
    # Each project's budget a month in US dollars, and other budgets as KEY=amount pairs, comma
    # separated (e.g. "DCL=20,GGD=2"). 0: not watched
    credit_watchdog_budget: float = Field(5, ge=0, le=100_000, allow_inf_nan=False)
    credit_watchdog_budgets: str = ""
    # Work on a plan (Claude Code, Grok) costs nothing extra. When a project's use in 30 days is
    # worth this much at list price, one low finding names a cheaper model for it. 0: never
    credit_watchdog_plan_budget: float = Field(500, ge=0, le=1_000_000, allow_inf_nan=False)
    # Oracle's daily look across everything APEX stores (src/daily_findings.py), at 6:30 every
    # morning: a few ranked findings with their evidence. false: none
    daily_findings: bool = True
    # Ventures' promotion suggestions (src/ventures/promotion.py): the local model drafts how a live
    # project could be promoted, one a week each at most, for Hunter's OK. Nothing is sent. false: none
    ventures_promotion: bool = True
    # Ventures' newsletters (src/ventures/newsletter.py): issues drafted from what a project published,
    # and once Hunter approves one, a draft campaign in Listmonk, never a sent one. Off until the API
    # user's name and token and a list are set. That user may only see and prepare campaigns: a key that
    # could start one is refused (src/ventures/listmonk.py). The URL is infra/listmonk's admin port on
    # this PC; the page is where Hunter opens it
    listmonk_url: str = "http://127.0.0.1:8151"
    listmonk_page: str = "https://lists-admin.lazerhal.dev"
    listmonk_api_user: str = ""
    listmonk_api_token: str = ""
    # Each project's list, as KEY=number of the list in Listmonk ("GGD=3")
    newsletter_lists: str = ""
    # Where to read what a project published, as KEY=address of its feed or sitemap. Without one it is
    # sitemap.xml under the project's Live URL
    newsletter_pages: str = ""
    # The machine shop's facts for Ventures' CRO role (src/ventures/shop.py), written on the Ventures
    # page: what it makes, its machines, its area and how Hunter signs. On this PC only, never in the repo
    ventures_shop_file: str = "~/.local/state/apex/shop.json"
    # Sentinel's findings ingestor (src/findings_ingest): every hour, Sentry errors and Plausible
    # traffic into findings, read only. false: none. Each source is off until its settings are set
    findings_ingest: bool = True
    # A Sentry token that can read issues and events (event:read) and nothing else
    sentry_token: str = ""
    sentry_url: str = "https://sentry.io"
    # Which Sentry projects each APEX project has, as KEY=org/project pairs, comma separated
    # (e.g. "GGD=hal-builds/geargamedaily,DCL=hal-builds/diycutlist-backend"). A key may repeat
    sentry_projects: str = ""
    # Plausible (self-hosted in infra/plausible): its address, a Stats API key, and each project's site
    # as KEY=domain pairs, comma separated (e.g. "GGD=geargamedaily.com")
    plausible_url: str = ""
    plausible_key: str = ""
    plausible_sites: str = ""
    # PostHog Cloud: its app address (us or eu), a personal API key with only Query: Read, and
    # each project's PostHog project id as KEY=id pairs, comma separated (e.g. "DCL=123456")
    posthog_url: str = "https://us.posthog.com"
    posthog_key: str = ""
    posthog_projects: str = ""
    # The Claude connector (src/connector): Claude sessions on this PC read APEX with the first key and
    # propose changes, each waiting for Hunter's approval, with the second. Two keys of their own,
    # which open nothing else. Empty: that half is off
    apex_connector_read_key: str = ""
    apex_connector_propose_key: str = ""
    # Projects it says nothing about, by key, comma separated: at first those whose questions Scout
    # too keeps on this PC (src/scout/pipeline.py LOCAL_ONLY_KEYS)
    apex_connector_leave_out: str = "VLF,BAT"
    # The same for Claude on the web, reading only (src/connector/web.py): the address the Cloudflare
    # tunnel gives it, and what proves that Cloudflare Access let Hunter in there. All four or it is off
    apex_connector_web_host: str = ""
    apex_connector_web_team: str = ""
    apex_connector_web_aud: str = ""
    apex_connector_web_email: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 24
    environment: str = "development"
    debug: bool = True

    @field_validator("jwt_secret_key")
    @classmethod
    def jwt_secret_key_is_long_enough(cls, value: str) -> str:
        if len(value.strip()) < MIN_SECRET_LENGTH:
            raise ValueError(f"JWT_SECRET_KEY must be set to at least {MIN_SECRET_LENGTH} characters")
        return value

    @field_validator("apex_internal_key", "apex_owner_bot_key", "apex_morpheus_key",
                     "apex_claude_otel_key", "litellm_claude_key", "apex_connector_read_key",
                     "apex_connector_propose_key")
    @classmethod
    def internal_key_is_long_enough(cls, value: str, info) -> str:
        name = info.field_name.upper()
        # It is sent as an HTTP header: outer spaces would be refused by httpx, so they go
        if value and not value.strip():
            raise ValueError(f"{name} must be at least {MIN_SECRET_LENGTH} characters")
        value = value.strip()
        if not value.isascii():
            raise ValueError(f"{name} must contain only ASCII characters")
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError(f"{name} must not contain control characters")
        if value and len(value) < MIN_SECRET_LENGTH:
            raise ValueError(f"{name} must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @model_validator(mode="after")
    def owner_bot_key_is_its_own(self):
        """The owner key is worth something only while nothing else knows it."""
        key = self.apex_owner_bot_key.strip()
        others = {str(getattr(self, name)).strip() for name in type(self).model_fields
                  if name != "apex_owner_bot_key"}
        if key and key in others:
            raise ValueError("APEX_OWNER_BOT_KEY must be a new key of its own, not another setting's")
        return self

    @model_validator(mode="after")
    def morpheus_key_is_its_own(self):
        """The agent's key opens only its own two routes: not if it is another key too."""
        key = self.apex_morpheus_key.strip()
        others = {str(getattr(self, name)).strip() for name in type(self).model_fields
                  if name != "apex_morpheus_key"}
        if key and key in others:
            raise ValueError("APEX_MORPHEUS_KEY must be a new key of its own, not another setting's")
        return self

    @model_validator(mode="after")
    def claude_otel_key_is_its_own(self):
        """Every Claude Code launch holds this key, so it must open nothing else."""
        key = self.apex_claude_otel_key.strip()
        others = {str(getattr(self, name)).strip() for name in type(self).model_fields
                  if name != "apex_claude_otel_key"}
        if key and key in others:
            raise ValueError("APEX_CLAUDE_OTEL_KEY must be a new key of its own, not another "
                             "setting's")
        return self

    @model_validator(mode="after")
    def litellm_claude_key_is_its_own(self):
        """It opens the paid model and nothing else: LiteLLM would hold another key to that too."""
        key = self.litellm_claude_key.strip()
        others = {str(getattr(self, name)).strip() for name in type(self).model_fields
                  if name != "litellm_claude_key"}
        if key and key in others:
            raise ValueError("LITELLM_CLAUDE_KEY must be a new key of its own, not another setting's")
        return self

    @model_validator(mode="after")
    def connector_keys_are_their_own(self):
        """Claude Code keeps these in its own settings, so each opens its half and nothing else."""
        for mine in ("apex_connector_read_key", "apex_connector_propose_key"):
            key = getattr(self, mine).strip()
            others = {str(getattr(self, name)).strip() for name in type(self).model_fields if name != mine}
            if key and key in others:
                raise ValueError(f"{mine.upper()} must be a new key of its own, not another setting's")
        return self

    @field_validator("apex_connector_leave_out")
    @classmethod
    def left_out_projects_are_keys(cls, value: str) -> str:
        keys = [key.strip().upper() for key in value.split(",") if key.strip()]
        if not all(re.fullmatch(PROJECT_KEY_PATTERN, key) for key in keys):
            raise ValueError("APEX_CONNECTOR_LEAVE_OUT must be project keys, comma separated, e.g. VLF,BAT")
        return ",".join(keys)

    @field_validator("apex_connector_web_host", "apex_connector_web_team", "apex_connector_web_aud",
                     "apex_connector_web_email")
    @classmethod
    def connector_web_setting_is_plain(cls, value: str, info) -> str:
        """A wrong one is no error here: it keeps the web out (connector_web_problems), not APEX down."""
        value = value.strip()
        if info.field_name != "apex_connector_web_aud":  # that one is compared as Cloudflare wrote it
            value = value.lower()
        if info.field_name in ("apex_connector_web_host", "apex_connector_web_team"):
            value = value.removeprefix("https://").rstrip("/")
        return value

    @field_validator("morpheus_url")
    @classmethod
    def morpheus_url_is_an_address(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        problem = "MORPHEUS_URL must be an http:// address, e.g. http://127.0.0.1:8766"
        try:
            parts = urlsplit(value)
            parts.port  # a port that is not a number raises here, not on the first call
        except ValueError:
            raise ValueError(problem) from None
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc \
                or parts.path or parts.query or parts.fragment or parts.port is None:
            raise ValueError(problem)
        # The agent only ever runs on this PC: Windows' own loopback (WSL mirrored networking)
        # or, with WSL's NAT networking, the Windows host, which is WSL's default gateway. A
        # public address or a name can never be that. A private address is taken here, since
        # the gateway can move when Windows restarts and APEX must still start; call() sends
        # the key only while the address is the gateway (another device on a home network or
        # a Docker bridge is never sent it)
        if not agent_host_could_be_local(parts.hostname):
            raise ValueError(f"{problem}: the host must be 127.0.0.1, or the Windows host's "
                             "address on WSL's network (`ip route show default dev eth0`)")
        return value

    @field_validator("ups_host")
    @classmethod
    def ups_host_is_this_pc(cls, value: str) -> str:
        # A false "on battery" from elsewhere would shut the PC down: the daemon is read only on
        # this PC (loopback) or the Windows host on WSL's network, as with MORPHEUS_URL
        value = value.strip() or "127.0.0.1"
        if not agent_host_could_be_local(value):
            raise ValueError("UPS_HOST must be 127.0.0.1, localhost or the Windows host's address "
                             "on WSL's network (`ip route show default dev eth0`)")
        return value

    @field_validator("ups_name")
    @classmethod
    def ups_name_is_a_name(cls, value: str) -> str:
        value = value.strip()
        if not value or not value.isascii() or not all(c.isalnum() or c in "-_." for c in value):
            raise ValueError("UPS_NAME must be NUT's name for the UPS: letters, digits, - _ or .")
        return value

    @field_validator("apex_timezone")
    @classmethod
    def timezone_is_known(cls, value: str) -> str:
        value = value.strip() or "America/Chicago"  # an empty APEX_TIMEZONE means the default
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("APEX_TIMEZONE must be an IANA time zone name, e.g. America/Chicago") from None
        return value

    @field_validator("gpu_backlog_hours")
    @classmethod
    def backlog_hours_are_hours(cls, value: str) -> str:
        value = value.replace(" ", "")
        found = re.fullmatch(r"([0-9]{1,2})-([0-9]{1,2})", value)
        if not found or int(found[1]) > 23 or int(found[2]) > 24 \
                or int(found[1]) == int(found[2]):
            raise ValueError("GPU_BACKLOG_HOURS must be two different hours as first-last, e.g. 1-6")
        return value

    @field_validator("morning_brief_time")
    @classmethod
    def brief_time_is_a_clock_time(cls, value: str) -> str:
        value = value.strip()
        if value:
            hour, _, minute = value.partition(":")
            if not (value.isascii() and hour.isdigit() and minute.isdigit() and len(hour) <= 2
                    and len(minute) == 2 and int(hour) < 24 and int(minute) < 60):
                raise ValueError("MORNING_BRIEF_TIME must be a time as HH:MM, e.g. 07:00, or empty")
            value = f"{int(hour):02d}:{minute}"
        return value

    @field_validator("ledger_stripe_keys")
    @classmethod
    def stripe_keys_are_restricted_and_named(cls, value: str) -> str:
        # The messages name the project key, never the Stripe key
        value = value.strip()
        seen, keys = set(), set()
        for pair in filter(None, (p.strip() for p in value.split(","))):
            project, sep, key = (part.strip() for part in pair.partition("="))
            # One Stripe account under two projects would move its records back and forth
            if key and key in keys:
                raise ValueError(f"LEDGER_STRIPE_KEYS: {project} has the same key as another "
                                 "project; each Stripe account belongs to one project")
            keys.add(key)
            if not sep or not re.fullmatch(PROJECT_KEY_PATTERN, project):
                raise ValueError("LEDGER_STRIPE_KEYS must be KEY=key pairs, comma separated, with "
                                 "each KEY a project key such as DCL")
            if project in seen:
                raise ValueError(f"LEDGER_STRIPE_KEYS has {project} twice")
            seen.add(project)
            # A restricted key is the only kind Stripe lets us limit to reading: a secret key
            # (sk_) could also charge, refund and pay out, so it is refused
            if not re.fullmatch(r"rk_(live|test)_[A-Za-z0-9]{10,250}", key):
                raise ValueError(f"LEDGER_STRIPE_KEYS: {project}'s key must be a Stripe restricted "
                                 "key (rk_live_... or rk_test_...) with only Balance transactions: "
                                 "Read")
        return value

    @field_validator("ledger_gumroad_token")
    @classmethod
    def gumroad_token_is_a_token(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9_\-]{20,200}", value):
            raise ValueError("LEDGER_GUMROAD_TOKEN must be a Gumroad access token: letters, "
                             "digits, - and _ only")
        return value

    @field_validator("ledger_gumroad_products")
    @classmethod
    def gumroad_products_are_named(cls, value: str) -> str:
        value = value.strip()
        seen = set()
        for pair in filter(None, (p.strip() for p in value.split(","))):
            # A product id can end in "=" (Gumroad's are base64), so the last "=" splits
            product, sep, project = (part.strip() for part in pair.rpartition("="))
            if not sep or not re.fullmatch(r"[A-Za-z0-9_\-=+/]{1,100}", product) \
                    or not re.fullmatch(PROJECT_KEY_PATTERN, project):
                raise ValueError("LEDGER_GUMROAD_PRODUCTS must be product_id=KEY pairs, comma "
                                 "separated, with each KEY a project key such as GGD")
            if product in seen:
                raise ValueError(f"LEDGER_GUMROAD_PRODUCTS has {product} twice")
            seen.add(product)
        return value

    @field_validator("credit_watchdog_budgets")
    @classmethod
    def credit_budgets_are_named(cls, value: str) -> str:
        value = value.strip()
        seen = set()
        for pair in filter(None, (p.strip() for p in value.split(","))):
            project, sep, amount = (part.strip() for part in pair.partition("="))
            if not sep or not re.fullmatch(PROJECT_KEY_PATTERN, project) \
                    or not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,2})?", amount) \
                    or float(amount) > 100_000:  # as CREDIT_WATCHDOG_BUDGET
                raise ValueError("CREDIT_WATCHDOG_BUDGETS must be KEY=amount pairs, comma "
                                 "separated, with each KEY a project key and each amount US "
                                 "dollars a month, e.g. DCL=20,GGD=2.50")
            if project in seen:
                raise ValueError(f"CREDIT_WATCHDOG_BUDGETS has {project} twice")
            seen.add(project)
        return value

    @field_validator("anthropic_admin_key")
    @classmethod
    def anthropic_key_is_an_admin_key(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"sk-ant-admin[A-Za-z0-9_\-]{10,300}", value):
            raise ValueError("ANTHROPIC_ADMIN_KEY must be an Anthropic Admin API key "
                             "(sk-ant-admin...), not a regular API key")
        return value

    @field_validator("railway_services", "render_services", "supabase_projects",
                     "search_console_sites", "ga4_properties", "railway_tokens",
                     "anthropic_cost_targets")
    @classmethod
    def ingest_pairs_are_named(cls, value: str, info) -> str:
        # The messages name the setting and the project key, never a token
        from src.service_ingest.targets import check_pairs
        return check_pairs(info.field_name, value)

    @field_validator("render_api_key")
    @classmethod
    def render_key_is_a_key(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"rnd_[A-Za-z0-9]{10,200}", value):
            raise ValueError("RENDER_API_KEY must be a Render API key (rnd_...)")
        return value

    @field_validator("supabase_access_token")
    @classmethod
    def supabase_token_is_a_token(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"sbp_[A-Za-z0-9]{20,200}", value):
            raise ValueError("SUPABASE_ACCESS_TOKEN must be a Supabase access token (sbp_...)")
        return value

    @model_validator(mode="after")
    def anthropic_targets_one_kind(self):
        # A key inside a workspace that is also listed would be counted twice, and the report
        # can't say which workspace a key is in: so key IDs, or workspaces, never both
        from src.service_ingest.targets import pairs
        kinds = {item.split("_", 1)[0] for _, item in pairs(self.anthropic_cost_targets)}
        if len(kinds) > 1:
            raise ValueError("ANTHROPIC_COST_TARGETS must name API key IDs (apikey_...) or "
                             "workspaces (wrkspc_...), not both: a key inside a listed workspace "
                             "would be counted twice")
        return self

    @model_validator(mode="after")
    def railway_tokens_for_every_service(self):
        from src.service_ingest.targets import pairs
        keys = {key for key, _ in pairs(self.railway_services)}
        tokens = {key for key, _ in pairs(self.railway_tokens)}
        if missing := sorted(keys - tokens):
            raise ValueError("RAILWAY_TOKENS has no token for " + ", ".join(missing)
                             + " (each project key in RAILWAY_SERVICES needs its project token)")
        return self

    @field_validator("sentry_url", "plausible_url", "posthog_url")
    @classmethod
    def address_is_web(cls, value: str, info) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return value
        try:
            parts = urlsplit(value)
            parts.port  # urlsplit only checks the port when it is read (https://host:bad)
        except ValueError:
            parts = None
        if not parts or parts.scheme not in ("http", "https") or not parts.hostname \
                or parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError(f"{info.field_name.upper()} must be an http(s) address with no "
                             "login, query or fragment and a numeric port if any, e.g. "
                             "https://plausible.example.com")
        return value

    @field_validator("sentry_token", "plausible_key", "posthog_key")
    @classmethod
    def token_is_one_word(cls, value: str, info) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9_\-.=+/]{8,500}", value):
            raise ValueError(f"{info.field_name.upper()} must be one token, with no spaces")
        return value

    @field_validator("sentry_projects")
    @classmethod
    def sentry_projects_are_named(cls, value: str) -> str:
        seen = set()
        for pair in value.split(","):
            if not pair.strip():
                continue
            key, _, project = (part.strip() for part in pair.partition("="))
            org, _, slug = project.partition("/")
            if not re.fullmatch(PROJECT_KEY_PATTERN, key) \
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", org) \
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,99}", slug):
                raise ValueError("SENTRY_PROJECTS must be KEY=org/project pairs, comma separated, "
                                 "e.g. GGD=hal-builds/geargamedaily")
            # One Sentry project under two APEX projects would give each issue two findings
            if (org, slug) in seen:
                raise ValueError(f"SENTRY_PROJECTS has {org}/{slug} twice")
            seen.add((org, slug))
        return value

    @field_validator("plausible_sites")
    @classmethod
    def plausible_sites_are_named(cls, value: str) -> str:
        seen = set()
        for pair in value.split(","):
            if not pair.strip():
                continue
            key, _, site = (part.strip() for part in pair.partition("="))
            if not re.fullmatch(PROJECT_KEY_PATTERN, key) \
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", site):
                raise ValueError("PLAUSIBLE_SITES must be KEY=domain pairs, comma separated, "
                                 "e.g. GGD=geargamedaily.com")
            if site.lower() in seen:
                raise ValueError(f"PLAUSIBLE_SITES has {site} twice")
            seen.add(site.lower())
        return value

    @field_validator("listmonk_url")
    @classmethod
    def listmonk_is_on_this_pc(cls, value: str) -> str:
        """APEX's key for Listmonk never leaves this PC: only its own port is an address for it."""
        value = value.strip().rstrip("/")
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{2,5}", value):
            raise ValueError("LISTMONK_URL must be Listmonk's admin port on this PC, e.g. "
                             "http://127.0.0.1:8151")
        return value

    @field_validator("listmonk_page")
    @classmethod
    def listmonk_page_is_an_address(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::[0-9]{2,5})?", value):
            raise ValueError("LISTMONK_PAGE must be the address you open Listmonk at, with no path, e.g. "
                             "https://lists-admin.example.com")
        return value

    @field_validator("listmonk_api_user", "listmonk_api_token")
    @classmethod
    def listmonk_key_is_one_word(cls, value: str, info) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9_.\-]{3,200}", value):
            raise ValueError(f"{info.field_name.upper()} must be one word, as Listmonk gives it")
        return value

    @field_validator("newsletter_lists")
    @classmethod
    def newsletter_lists_are_numbers(cls, value: str) -> str:
        keys, lists = set(), set()
        for pair in filter(None, (p.strip() for p in value.split(","))):
            key, _, number = (part.strip() for part in pair.partition("="))
            if not re.fullmatch(PROJECT_KEY_PATTERN, key) or not re.fullmatch(r"[1-9][0-9]{0,8}", number):
                raise ValueError("NEWSLETTER_LISTS must be KEY=number pairs, comma separated, e.g. GGD=3")
            if key in keys or number in lists:  # one list for two projects would get both's issues
                raise ValueError(f"NEWSLETTER_LISTS has {key if key in keys else number} twice")
            keys.add(key)
            lists.add(number)
        return value.strip()

    @field_validator("newsletter_pages")
    @classmethod
    def newsletter_pages_are_addresses(cls, value: str) -> str:
        keys = set()
        for pair in filter(None, (p.strip() for p in value.split(","))):
            key, _, url = (part.strip() for part in pair.partition("="))
            if not re.fullmatch(PROJECT_KEY_PATTERN, key) \
                    or not re.fullmatch(r"https?://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{2,5})?(?:/[^\s<>\"\\]*)?", url):
                raise ValueError("NEWSLETTER_PAGES must be KEY=address pairs, comma separated, e.g. "
                                 "GGD=https://example.com/feed.xml")
            if key in keys:
                raise ValueError(f"NEWSLETTER_PAGES has {key} twice")
            keys.add(key)
        return value.strip()

    @field_validator("posthog_projects")
    @classmethod
    def posthog_projects_are_named(cls, value: str) -> str:
        seen, keys = set(), set()
        for pair in value.split(","):
            if not pair.strip():
                continue
            key, _, project_id = (part.strip() for part in pair.partition("="))
            # PostHog Cloud numbers its projects; the id goes into the query's address
            if not re.fullmatch(PROJECT_KEY_PATTERN, key) \
                    or not re.fullmatch(r"[1-9][0-9]{0,11}", project_id):
                raise ValueError("POSTHOG_PROJECTS must be KEY=project id pairs, comma separated, "
                                 "e.g. DCL=123456")
            # One PostHog project under two APEX projects would give each finding twice
            if project_id in seen:
                raise ValueError(f"POSTHOG_PROJECTS has project {project_id} twice")
            # Two PostHog projects under one APEX key would give it two findings of a kind a week
            if key.upper() in keys:
                raise ValueError(f"POSTHOG_PROJECTS has {key} twice")
            seen.add(project_id)
            keys.add(key.upper())
        return value

    @property
    def connector_left_out(self) -> list[str]:
        """APEX_CONNECTOR_LEAVE_OUT as a list of project keys."""
        return [key for key in self.apex_connector_leave_out.split(",") if key]

    @property
    def connector_web_problems(self) -> list[str]:
        """What is missing or wrong in the APEX_CONNECTOR_WEB_ settings. Anything at all: the web can't
        reach the connector."""
        found = []
        for name, form, example in CONNECTOR_WEB_SETTINGS:
            value = getattr(self, name)
            if not value:
                found.append(f"{name.upper()} is not set")
            elif not re.fullmatch(form, value, re.ASCII):
                found.append(f"{name.upper()} must look like this: {example}")
        return found

    @property
    def gpu_backlog_window(self) -> tuple[int, int]:
        """GPU_BACKLOG_HOURS: the hour it starts at, and the one it ends at."""
        start, _, end = self.gpu_backlog_hours.partition("-")
        return int(start), int(end)

    @property
    def credit_budgets(self) -> dict[str, float]:
        """The projects with a model budget of their own: {key: US dollars a month}."""
        pairs = (pair.partition("=") for pair in self.credit_watchdog_budgets.split(",")
                 if pair.strip())
        return {key.strip(): float(amount) for key, _, amount in pairs}

    @property
    def sentry_project_list(self) -> list[tuple[str, str, str]]:
        """Each APEX project key with one of its Sentry projects: (key, org, project)."""
        found = []
        for pair in self.sentry_projects.split(","):
            if pair.strip():
                key, _, project = (part.strip() for part in pair.partition("="))
                org, _, slug = project.partition("/")
                found.append((key, org, slug))
        return found

    @property
    def plausible_site_list(self) -> list[tuple[str, str]]:
        """Each APEX project key with its Plausible site: (key, domain)."""
        pairs = (pair.partition("=") for pair in self.plausible_sites.split(",") if pair.strip())
        return [(key.strip(), site.strip()) for key, _, site in pairs]

    @property
    def posthog_project_list(self) -> list[tuple[str, str]]:
        """Each APEX project key with its PostHog project id: (key, id)."""
        pairs = (pair.partition("=") for pair in self.posthog_projects.split(",") if pair.strip())
        return [(key.strip(), project_id.strip()) for key, _, project_id in pairs]

    @property
    def posthog_ready(self) -> bool:
        # The list, not the raw text: "," names no project
        return bool(self.posthog_url and self.posthog_key and self.posthog_project_list)

    @property
    def sentry_ready(self) -> bool:
        return bool(self.sentry_token and self.sentry_url and self.sentry_projects.strip())

    @property
    def plausible_ready(self) -> bool:
        return bool(self.plausible_url and self.plausible_key and self.plausible_sites.strip())

    @property
    def ledger_stripe_accounts(self) -> dict[str, str]:
        """Each project key and its Stripe key."""
        pairs = (pair.partition("=") for pair in self.ledger_stripe_keys.split(",") if pair.strip())
        return {project.strip(): key.strip() for project, _, key in pairs}

    @property
    def ledger_gumroad_product_map(self) -> dict[str, str]:
        """Each Gumroad product id and the project key it belongs to."""
        pairs = (pair.rpartition("=") for pair in self.ledger_gumroad_products.split(",")
                 if pair.strip())
        return {product.strip(): project.strip() for product, _, project in pairs}

    @property
    def ups_stop_project_list(self) -> list[str]:
        return list(dict.fromkeys(name.strip() for name in self.ups_stop_projects.split(",")
                                  if name.strip()))

    @property
    def machine_disk_list(self) -> list[str]:
        return list(dict.fromkeys(os.path.normpath(path.strip())
                                  for path in self.machine_disks.split(",") if path.strip()))

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        """An empty DATABASE_URL in the environment counts as not set, so the one in .env is used.
        Only that one: for others, empty has a meaning (an empty APEX_INTERNAL_KEY turns bot auth
        off), which env_ignore_empty would lose."""
        def environment():
            values = env_settings()
            if values.get("database_url") == "":
                del values["database_url"]
            return values

        def dotenv():
            # RAILWAY_TOKENS is taken from .env as written. python-dotenv expands ${NAME}, which
            # could turn a token into another valid-looking one before its check runs; read
            # literally, a token with $ in it is refused. Every other setting still expands
            values = dotenv_settings()
            if "railway_tokens" in values:
                literal = _literal_dotenv_value(dotenv_settings, "railway_tokens")
                if literal is not None:
                    values["railway_tokens"] = literal
            return values
        return init_settings, environment, dotenv, file_secret_settings

    class Config:
        env_file = ".env"
        extra = "ignore"  # a line APEX no longer knows, or doesn't know yet, must not stop it
        case_sensitive = False
        hide_input_in_errors = True  # startup errors must not print secrets

def _literal_dotenv_value(source, name: str) -> str | None:
    """One setting's value in the .env file(s) the dotenv source reads, with no ${NAME} expansion.
    The last file that sets it wins, as in pydantic-settings. None: no file sets it."""
    from pathlib import Path
    from dotenv import dotenv_values
    files = getattr(source, "env_file", None)
    if not files:
        return None
    if isinstance(files, (str, os.PathLike)):
        files = [files]
    found = None
    for file in files:
        path = Path(file).expanduser()
        if not path.is_file():
            continue
        values = dotenv_values(path, encoding=getattr(source, "env_file_encoding", None),
                               interpolate=False)
        for key, value in values.items():
            if key.lower() == name and value is not None:
                found = value
    return found


@lru_cache()
def get_settings() -> Settings:
    return Settings()

def migration_database_url() -> str:
    """The database URL for alembic: DATABASE_URL from the environment if set, else the app settings
    (which also read .env). Alembic runs synchronously, so an asyncpg URL is turned into the plain form."""
    url = os.environ.get("DATABASE_URL") or get_settings().database_url
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)
