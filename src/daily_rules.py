"""The rules behind Oracle's daily findings: what in a project's stored data is worth a finding, how bad
it is, what it rests on and what to do first.

Plain rules, no model and no database here: src/daily_findings.py reads the facts. A rule says nothing
about what it has no fresh data for; that is named as not looked at instead.

Errors, traffic in Plausible, the app funnel, model spend and documents behind the code have readers of
their own that make their findings (src/findings_ingest, src/ledger/watchdog.py, src/scribe/freshness.py).
These rules are for what those leave out, and for what only shows when two sources are put side by side.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

SEVERITIES = ("critical", "high", "medium", "low")  # most severe first
# How the day's list is ordered: a finding's points
SEVERITY_POINTS = {"critical": 100, "high": 60, "medium": 30, "low": 10}
LIVE_POINTS = 10          # the project is live, so somebody may notice
SOURCE_POINTS = 5         # for each further source that says the same, two at most
MAX_FURTHER_SOURCES = 2

# Numbers of 7 days, against the 7 days before. Small ones move a lot by themselves
FALL, BIG_FALL = -30, -50   # percent
STEADY = -5                 # from here on up it didn't fall
VISITORS_BEFORE = 50        # as Plausible's findings
CLICKS_BEFORE = 20
CLICKS_SAY_OTHERWISE = 10   # with GA4 at zero, this many clicks mean that its tag is gone
VIEWS_ENOUGH = 300          # in search results
FIRST_PAGE, SECOND_PAGE = 10, 20  # average position
LOW_CLICK_RATE = 2.0        # percent, for a result on the first page
VISITORS_COULD_PAY = 100
RENEWS_WITHIN = 14          # days
SMALL_AMOUNT = 10.0         # US dollars
# How old an open task that is urgent may get while work goes on elsewhere in its project
TASK_DAYS = {"critical": 7, "high": 21}

# Not made to be visited or to earn: APEX itself, a trading system
NOT_FOR_VISITORS = ("infrastructure", "governed-system")
WORKED_ON = ("active-development", "live")

GITHUB, HOSTS, GA4, SEARCH, COSTS, INCOME, TASKS, FRICTION, REGISTRY = (
    "GitHub", "Hosting", "GA4", "Search Console", "Costs", "Income", "Tasks", "Friction log",
    "Reuse registry")
OTHER = "Other findings"  # those that other modules made


# ── What the rules go by ──────────────────────────────────────────

@dataclass(frozen=True)
class Evidence:
    source: str
    text: str
    at: datetime | None = None  # when APEX read it. None: APEX's own records, as they stand


@dataclass(frozen=True)
class Code:
    """A project's repo, as Sentinel's GitHub ingestor last read it."""
    at: datetime
    branch: str
    ci: str | None
    sha: str | None = None
    message: str | None = None
    commit_at: datetime | None = None
    commits_7d: int = 0
    open_prs: int = 0
    url: str | None = None  # of the newest commit
    # Another project with the same repo comes first: what is wrong with the repo is said there
    said_elsewhere: bool = False


@dataclass(frozen=True)
class Host:
    """One hosted part (Railway, Render, Supabase)."""
    source: str
    name: str
    status: str
    health: str
    at: datetime
    url: str | None = None
    deploying: bool = False  # nothing runs yet, but it is on its way
    id: str = ""             # tells it apart from the project's other parts

    @property
    def subject(self) -> str:
        return slug(self.id or self.name)


@dataclass(frozen=True)
class Visits:
    """GA4's last 7 days of one property. change: percent on the 7 days before, None if unknown."""
    at: datetime
    users: int
    change: int | None = None
    channels: str | None = None
    was: int | None = None  # the 7 days before, where change can't tell it: at -100%


@dataclass(frozen=True)
class Search:
    """Search Console's 7 days of one site."""
    at: datetime
    site: str
    days: str
    clicks: int
    clicks_change: int | None
    views: int
    views_change: int | None
    rate: float      # percent
    position: float
    top_query: str | None = None
    was: int | None = None  # its clicks the 7 days before, as in Visits
    id: str = ""            # tells it apart from another site: two long names can start alike

    @property
    def subject(self) -> str:
        return slug(self.id or self.site)


@dataclass(frozen=True)
class Money:
    cost_usd: float | None  # a month; None: some of it isn't known
    earned: bool            # any income in the last 30 days, or some written in its documents
    income_source: str      # where "nothing" is from


@dataclass(frozen=True)
class Renewal:
    """A vendor that is paid again soon while nothing that uses it is being worked on."""
    vendor: str
    amount_usd: float
    billing: str
    on: date
    days: int
    used_by: str  # "Old Shop (retired)"
    id: str       # the vendor's: two names can look alike


@dataclass(frozen=True)
class Waiting:
    """An urgent task that is open and not blocked. days: since it was made (APEX doesn't keep when it
    became urgent)."""
    id: str
    title: str
    priority: str
    type: str
    days: int


@dataclass(frozen=True)
class Trouble:
    """An open item of the friction log (src/friction.py)."""
    ref: str
    source: str
    kind: str
    severity: str
    title: str
    detail: str | None = None
    times: int | None = None
    days: int | None = None
    last_at: datetime | None = None


@dataclass
class Facts:
    """What APEX holds about one project. A source that is set up and could not be read, or not
    lately, has no data here and stands in unread."""
    key: str
    name: str
    stage: str
    type: str
    code: Code | None = None
    hosts: list[Host] = field(default_factory=list)
    visits: list[Visits] = field(default_factory=list)
    search: list[Search] = field(default_factory=list)
    nobody_on_google: bool = False  # Search Console was read, and Google showed the site to nobody
    money: Money | None = None
    renewals: list[Renewal] = field(default_factory=list)
    tasks: list[Waiting] = field(default_factory=list)  # the most urgent first, then the oldest
    friction: list[Trouble] = field(default_factory=list)  # the worst first
    gone: list[str] = field(default_factory=list)  # registry entries whose file isn't there any more
    # What other modules' open findings are about, as their refs say it: ("plausible", "visitors")
    said: frozenset[tuple[str, str]] = frozenset()
    unread: frozenset[str] = frozenset()

    @property
    def live(self) -> bool:
        return self.stage == "live"

    @property
    def for_visitors(self) -> bool:
        return self.live and self.type not in NOT_FOR_VISITORS


@dataclass
class Candidate:
    """A finding a rule wants there to be."""
    rule: str
    type: str
    severity: str
    title: str
    why: str
    step: str
    evidence: list[Evidence]
    benefit: str | None = None
    # Tells two findings of one rule in one project apart. One word
    subject: str | None = None
    # Set by look()
    project_key: str = ""
    points: int = 0

    @property
    def family(self) -> str:
        """The start of its finding's ref; the day it was made follows."""
        return " ".join(filter(None, (SOURCE, self.rule, self.subject))) + " "


SOURCE = "daily"  # the first word of every ref


def points(severity: str, live: bool, sources: int = 1) -> int:
    return (SEVERITY_POINTS.get(severity, 0) + LIVE_POINTS * live
            + SOURCE_POINTS * min(max(sources - 1, 0), MAX_FURTHER_SOURCES))


def before(now: int, change: int | None) -> int | None:
    """The figure of the 7 days before, from the one now and its change in percent. None when that
    can't be told: at -100% nothing is left to work it out from."""
    if change is None or change <= -100:
        return None
    return round(now / (1 + change / 100))


def count(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def _changed(change: int | None) -> str:
    return "" if change is None else f" ({change:+d}% on the 7 days before)"


def _visits(v: Visits) -> Evidence:
    return Evidence(GA4, f"{count(v.users, 'visitor')} in 7 days{_changed(v.change)}", v.at)


def _search(s: Search) -> Evidence:
    if not s.views:
        return Evidence(SEARCH, f"{s.site}, {s.days}: Google showed it to nobody"
                                + (f", after {count(s.was, 'click')} the 7 days before" if s.was else ""), s.at)
    return Evidence(SEARCH, f"{s.site}, {s.days}: {count(s.clicks, 'click')}{_changed(s.clicks_change)} "
                            f"from {count(s.views, 'view')}{_changed(s.views_change)}, a click rate of "
                            f"{s.rate:g}% at average position {s.position:g}", s.at)


def _newest_commit(code: Code) -> Evidence | None:
    if not code.sha:
        return None
    when = f", {code.commit_at:%b} {code.commit_at.day}" if code.commit_at else ""
    return Evidence(GITHUB, f"the newest commit on {code.branch} is {code.sha[:7]}{when}: "
                            f"{code.message or 'no message'}", code.at)


# ── The rules ─────────────────────────────────────────────────────

def down(f: Facts) -> list[Candidate]:
    """One for each part: an answer about one says nothing about the others."""
    bad = [h for h in f.hosts if h.health == "bad"]
    others = len(bad) - 1
    too = f", and {count(others, 'other hosted part is', 'other hosted parts are')} down too" if others else ""
    commit = _newest_commit(f.code) if f.code else None
    return [Candidate(
        "down", "bug-fix", "critical" if f.live else "medium", f"{h.name} is down on {h.source}",
        f"{h.source} says {h.status} for {h.name}{too}."
        + (" The project is live, so its visitors may see it." if f.live else ""),
        f"Open {h.name} on {h.source} and look at its status and logs. If the project is paused, restore it there."
        if h.source == "Supabase" else
        f"Open {h.name} on {h.source} and read the log of its last deploy. If the newest change "
        "broke it, go back to the last deploy that worked.",
        [Evidence(h.source, f"{h.name}: {h.status}" + (f", {h.url}" if h.url else ""), h.at),
         *([commit] if commit else [])],
        "It works again", subject=h.subject) for h in bad]


def ci(f: Facts) -> list[Candidate]:
    code = f.code
    if code is None or code.ci != "failure" or code.said_elsewhere:
        return []
    evidence = [Evidence(GITHUB, f"checks fail on {code.branch}"
                                 + (f" at {code.sha[:7]}" if code.sha else "")
                                 + (f", {code.url}" if code.url else ""), code.at)]
    if commit := _newest_commit(code):
        evidence.append(commit)
    if code.open_prs:
        evidence.append(Evidence(GITHUB, f"{count(code.open_prs, 'pull request')} open", code.at))
    return [Candidate(
        "ci", "bug-fix", "high" if f.live else "medium", f"Checks fail on {code.branch}",
        f"The newest commit on {code.branch} doesn't pass its checks, so nothing merged after it is "
        "known to work.",
        "Open the failed check from the commit's page, fix it on a branch and merge that before "
        "anything else.",
        evidence, "What is merged is checked again")]


def tag(f: Facts) -> list[Candidate]:
    clicks = sum(s.clicks for s in f.search)
    # With one property unread, the visitors may be counted there
    if not f.for_visitors or not f.visits or GA4 in f.unread or any(v.users for v in f.visits) \
            or clicks < CLICKS_SAY_OTHERWISE:
        return []
    return [Candidate(
        "tag", "bug-fix", "high", "GA4 counts nobody, but Google sends visitors",
        f"GA4 saw no visit in 7 days, while Google's search sent {count(clicks, 'click')}. So the visitors "
        "are there and the counting isn't.",
        "Open the site, look for the request to google-analytics.com in the browser's network tab, and put "
        "the GA4 tag back if there is none.",
        [_visits(v) for v in f.visits] + [_search(s) for s in f.search],
        "Its traffic is counted again")]


def _worst(items, change: str, now: str, least: int):
    """The item that fell most, of those that had enough the week before."""
    fell = [i for i in items if (getattr(i, change) or 0) <= FALL
            and (i.was or before(getattr(i, now), getattr(i, change)) or 0) >= least]
    return min(fell, key=lambda i: getattr(i, change), default=None)


def _fewer_clicks(f: Facts) -> Search | None:
    return _worst(f.search, "clicks_change", "clicks", CLICKS_BEFORE)


def _from_google(f: Facts) -> str:
    """How Google's part in a fall of the visitors ends the sentence, when it didn't fall enough to be the
    finding itself."""
    changes = [s.clicks_change for s in f.search]
    if not changes or None in changes or SEARCH in f.unread or min(changes) <= FALL:
        return "."  # not known, or a big fall of a few clicks, so not said
    if min(changes) >= STEADY:
        return ", and Google's search didn't send fewer: they are missing from somewhere else."
    return f", and Google's search sent fewer too, though not by as much ({min(changes):+d}%)."


def traffic(f: Facts) -> list[Candidate]:
    if not f.for_visitors:
        return []
    if ("plausible", "visitors") in f.said or OTHER in f.unread:
        return []  # Plausible's own finding tells this fall, or may: GA4 and Google would tell it again
    v, s = _worst(f.visits, "change", "users", VISITORS_BEFORE), _fewer_clicks(f)
    # With one property or site unread, the visitors may have moved there
    v, s = None if GA4 in f.unread else v, None if SEARCH in f.unread else s
    if v and not v.users and tag(f):
        v = None  # it isn't the visitors that are gone
    if v is None and s is None:
        return []
    title = (f"Visitors down {-v.change}%, to {v.users:,} in 7 days" if v else
             f"Clicks from Google down {-s.clicks_change}%, to {s.clicks:,} in 7 days")
    if s and (s.views_change or 0) <= FALL:
        why = "Google shows the site less than the week before, and so fewer people click."
        step = ("In Search Console, open Pages under Indexing and look for pages that Google dropped, then "
                "compare the two weeks by query to see which searches were lost.")
    elif s:
        why = "Google shows the site about as often as the week before, but fewer people click."
        step = ("In Search Console, compare the two weeks by query, and look at the title and the text Google "
                "shows for the one that lost most clicks.")
    elif not v.users:
        why = (f"GA4 counted nobody, after {count(v.was or 0, 'visitor')} the week before. Either nobody can reach "
               "the site, or it doesn't load the GA4 tag any more.")
        step = ("Open the site. If it works, look for the request to google-analytics.com in the browser's "
                "network tab, and put the GA4 tag back if there is none.")
    else:
        why = "Fewer people came than the week before" + _from_google(f)
        step = ("In GA4, open Traffic acquisition and compare the two weeks: the channel that fell says where "
                "to look.")
    if v and s:
        why = "GA4 and Search Console both say so. " + why
    evidence = [_visits(x) for x in ([v] if v else f.visits)] + [_search(x) for x in ([s] if s else f.search)]
    if v and v.channels:
        evidence.append(Evidence(GA4, f"this week's visits came from {v.channels}", v.at))
    if f.code and f.code.commits_7d:
        evidence.append(Evidence(GITHUB, f"{count(f.code.commits_7d, 'commit')} on {f.code.branch} in the "
                                         "same days: one of them may have changed it", f.code.at))
    big = (v and v.change <= BIG_FALL) or (s and s.clicks_change <= BIG_FALL)
    return [Candidate("traffic", "traffic-opportunity", "high" if big else "medium", title, why, step,
                      evidence, "The lost visitors come back")]


def search(f: Facts) -> list[Candidate]:
    """Shown in Google often, but clicked seldom or a page too far down."""
    if not f.for_visitors:
        return []
    found = []  # one for each site: an answer about one says nothing about the others
    for s in sorted(f.search, key=lambda s: -s.views):
        if s.views < VIEWS_ENOUGH or s is _fewer_clicks(f):  # a fall comes first: traffic()
            continue
        query = f' for "{s.top_query}"' if s.top_query else ""
        if s.position <= FIRST_PAGE and s.rate < LOW_CLICK_RATE:
            found.append(Candidate(
                "search", "traffic-opportunity", "medium",
                f"Shown {s.views:,} times on Google, clicked {count(s.clicks, 'time')}",
                f"The site stands on Google's first page on average (position {s.position:g}), but only "
                f"{s.rate:g}% click. The title or the text under it doesn't say what they look for.",
                f"Rewrite the title and the description of the page that Google shows{query}, and look at the "
                "click rate again in two weeks.",
                [_search(s)], "More visitors from the same place in Google", subject=s.subject))
        elif FIRST_PAGE < s.position <= SECOND_PAGE:
            found.append(Candidate(
                "search", "traffic-opportunity", "low",
                f"Almost on Google's first page: {s.views:,} views at position {s.position:g}",
                "Google shows the site often, but mostly on its second page, where few people look.",
                f"Add to the page that Google shows{query}: answer that search more fully, and link to it from "
                "the site's other pages.",
                [_search(s)], "A place on the first page brings most of the clicks", subject=s.subject))
    return found


def earns(f: Facts) -> list[Candidate]:
    users = sum(v.users for v in f.visits)
    if not f.for_visitors or GA4 in f.unread or f.money is None or f.money.earned \
            or users < VISITORS_COULD_PAY:
        return []
    cost = f.money.cost_usd
    evidence = [*(_visits(v) for v in f.visits), Evidence(INCOME, f.money.income_source)]
    if cost is not None:
        evidence.append(Evidence(COSTS, f"${cost:,.2f} a month"))
    return [Candidate(
        "earns", "monetisation", "medium" if cost else "low",
        f"{users:,} visitors in 7 days, and no income in 30",
        "People use it, and it brings in nothing" + (f" while it costs ${cost:,.2f} a month." if cost else "."),
        "Pick the page that is visited most and try one way to earn on it: an affiliate link, a paid plan or "
        "a product. If it earns somewhere APEX can't see, connect that to Ledger instead.",
        evidence, "It starts to pay for itself")]


def renewal(f: Facts) -> list[Candidate]:
    return [Candidate(
        "renewal", "cost-reduction", "medium" if r.amount_usd >= SMALL_AMOUNT else "low",
        f"{r.vendor} renews on {r.on:%b} {r.on.day} for ${r.amount_usd:,.2f}: still needed?",
        f"Only {r.used_by} uses it, and nobody works on that now.",
        f"If it isn't needed, cancel it before {r.on:%b} {r.on.day}. If it is, reject this.",
        [Evidence(COSTS, f"{r.vendor}: ${r.amount_usd:,.2f}, {r.billing}, renews in {count(r.days, 'day')}"),
         Evidence(COSTS, f"used by {r.used_by}")],
        f"${r.amount_usd:,.2f} saved", subject=slug(r.id)) for r in f.renewals]


# What kind of finding a task of each type makes (the kinds in APEX_MARKDOWN_SCHEMA.md)
TASK_KINDS = {"bug": "bug-fix", "security": "security", "documentation": "doc-fix",
              "infrastructure": "performance", "research": "experiment"}


def tasks(f: Facts) -> list[Candidate]:
    """One for each: an answer about one task says nothing about the others."""
    if f.code is None or not f.code.commits_7d:
        return []
    return [Candidate(
        "tasks", TASK_KINDS.get(t.type, "ux-improvement"),
        "medium" if t.priority == "critical" else "low",
        f"A {t.priority} task has been open for {t.days} days: {t.title}",
        "Work goes on in this project, but not on this.",
        "Do it next, or lower its priority if it isn't that urgent any more.",
        [Evidence(TASKS, f"{t.priority}, open for {t.days} days: {t.title}"),
         Evidence(GITHUB, f"{count(f.code.commits_7d, 'commit')} on {f.code.branch} in 7 days", f.code.at)],
        "What matters most is done first", subject=slug(t.id))
        for t in f.tasks if t.days >= TASK_DAYS.get(t.priority, 10 ** 6)]


FRICTION_STEPS = {
    "report": "Fix it, or make it a task with a priority. Then mark it fixed in the friction log.",
    "event": "Read APEX's log around the last time it happened and fix the cause. Then mark it fixed in the "
             "friction log.",
    "approval": "Decide whether APEX should ask for this at all, and take it out or change it if not.",
    "alert": "Fix the cause, or raise the alert's limit if this is normal for the PC.",
    "issue": "Fix it, or write down in docs/known-issues.md why it stays.",
}


def friction(f: Facts) -> list[Candidate]:
    found = []
    for t in f.friction:
        # A one-off isn't worth a finding: what is bad, or what came up on several days
        if t.severity not in ("critical", "high") and (t.days or 0) < 3:
            continue
        often = f"{count(t.times, 'time')} on {count(t.days or 1, 'day')}" if t.times else "still open"
        last = f", the last on {t.last_at:%b} {t.last_at.day}" if t.times and t.last_at else ""
        found.append(Candidate(
            "friction", "bug-fix" if t.kind == "bug" else "ux-improvement", t.severity, t.title,
            {"report": f"You said so {often}{last}.",
             "issue": "It is a known issue in the project's documents, and still open."}.get(
                 t.source, f"It happened {often}{last}."),
            FRICTION_STEPS.get(t.source, FRICTION_STEPS["event"]),
            [Evidence(FRICTION, often + last), *([Evidence(FRICTION, t.detail)] if t.detail else [])],
            "It stops getting in the way", subject=t.ref))
    return found


def registry(f: Facts) -> list[Candidate]:
    if not f.gone:
        return []
    return [Candidate(
        "registry", "doc-fix", "low",
        f"{count(len(f.gone), 'reuse registry entry points', 'reuse registry entries point')} at code that is gone",
        "The file or folder isn't on the project's main branch any more, so whoever wants to reuse it finds "
        "nothing.",
        "On the Reuse page, point it at the code's new place, or delete it.",
        [Evidence(REGISTRY, text) for text in f.gone[:3]], "The registry can be trusted")]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "none"


@dataclass(frozen=True)
class Rule:
    look: Callable[[Facts], list[Candidate]]
    # What it reads. While one of these is unread, that it finds nothing says nothing
    sources: tuple[str, ...]
    stages: tuple[str, ...] | None = WORKED_ON  # None: whatever its stage
    # How long Hunter's answer to its finding stands: (done, rejected), in days. After that, what is
    # still so gets a new finding
    stands: tuple[int, int] = (14, 90)


RULES = {
    # Something broken: "done" that isn't so the next day was not done
    "down": Rule(down, (HOSTS,), stands=(1, 7)),
    "ci": Rule(ci, (GITHUB,), stands=(1, 7)),
    "tag": Rule(tag, (GA4, SEARCH), stands=(2, 30)),
    "traffic": Rule(traffic, (GA4, SEARCH, OTHER)),
    "search": Rule(search, (SEARCH,), stands=(30, 90)),
    "earns": Rule(earns, (GA4, COSTS, INCOME), stands=(60, 180)),
    "renewal": Rule(renewal, (COSTS,), stages=None, stands=(30, 330)),
    "tasks": Rule(tasks, (TASKS, GITHUB)),
    "friction": Rule(friction, (FRICTION,)),
    "registry": Rule(registry, (REGISTRY,), stages=None),
}


def look(f: Facts) -> list[Candidate]:
    """Every finding the rules want for a project, the first ones the most important."""
    found = []
    for rule in RULES.values():
        if rule.stages is not None and f.stage not in rule.stages:
            continue
        for candidate in rule.look(f):
            candidate.project_key = f.key
            candidate.points = points(candidate.severity, f.live, len({e.source for e in candidate.evidence}))
            found.append(candidate)
    return sorted(found, key=lambda c: -c.points)  # stable: in the rules' order within the same points


def _unsure(f: Facts) -> set[str]:
    """The rules that can't say that what they found before is over: checks still run, or nobody is
    counted at all any more, which is no recovery."""
    unsure = set()
    if f.code and f.code.ci not in ("success", "failure", "none") and not f.code.said_elsewhere:
        unsure.add("ci")
    # One property or site that never had anybody says nothing beside another that has
    if any((v.change or 0) <= -100 for v in f.visits) or any((s.clicks_change or 0) <= -100 for s in f.search) \
            or (f.visits and not any(v.users for v in f.visits)) \
            or (f.nobody_on_google and not f.visits and not any(s.clicks for s in f.search)):
        unsure.add("traffic")
    return unsure


def settled(f: Facts) -> list[str]:
    """The start of the refs whose open findings are over if no rule wants them today: not those of a
    rule that lacked something it reads, or that can't tell yet."""
    starts = [f"{SOURCE} {name} " for name, rule in RULES.items()
              if not f.unread & set(rule.sources) and name not in _unsure(f)]
    if any(h.deploying for h in f.hosts) and (whole := f"{SOURCE} down ") in starts:
        # The part that is being deployed may still be down; the others are known
        starts.remove(whole)
        starts += [f"{whole}{h.subject} " for h in f.hosts if not h.deploying]
    return starts
