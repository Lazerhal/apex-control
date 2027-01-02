"""Ventures' newsletters: what a site published (src/ventures/published.py), the issue made of it
(newsletter.py), and the way into Listmonk as a draft campaign and no further (listmonk.py)."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import approvals, llm
from src.config import Settings, get_settings
from src.db.models import Project
from src.ventures import drafts, listmonk, newsletter, published
from src.ventures.cmo import CMO
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_ventures import one, page, role_of

NOW = datetime.now(timezone.utc)
SITE = "https://tales.example.com"
GOOD_KEY = ["campaigns:get", "campaigns:manage"]


def day(ago: float) -> str:
    return (NOW - timedelta(days=ago)).isoformat()


# ── A site, and Listmonk as v6.2.0 answers ────────────────────────

class Site:
    """Answers with what it holds: a path's text, or its status."""

    def __init__(self, **pages):
        self.pages, self.asked = {}, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        found = self.pages.get(request.url.path, 404)
        return httpx.Response(found) if isinstance(found, int) else httpx.Response(200, stream=httpx.ByteStream(found.encode()))

    def reader(self) -> published.Reader:
        return published.Reader(httpx.AsyncClient(transport=httpx.MockTransport(self), follow_redirects=True))

    def sitemap(self, *pages) -> None:
        """(path, days ago or None, its HTML or None) for each."""
        self.pages["/sitemap.xml"] = '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' \
            + "".join(f"<url><loc>{SITE}{path}</loc>" + (f"<lastmod>{day(ago)}</lastmod>" if ago is not None else "")
                      + "</url>" for path, ago, _ in pages) + "</urlset>"
        self.pages.update({path: html for path, _, html in pages if html is not None})


def html(title, about="", published_at=None) -> str:
    return (f"<html><head><title>{title} | Gear Tales</title><meta name=\"description\" content=\"{about}\">"
            + (f'<script type="application/ld+json">{{"datePublished": "{published_at}"}}</script>' if published_at else "")
            + "</head><body>Read on</body></html>")


def two_guides() -> Site:
    site = Site()
    site.sitemap(("/", 0, None), ("/badger", 1, html("Badgers after dark", "When badgers leave the sett")),
                 ("/perch", 3, html("Perch under ice", "Small jigs for cold water")), ("/old", 200, html("Old")))
    return site


class FakeListmonk:
    def __init__(self, rights=GOOD_KEY, role=7, kind="api"):
        self.rights, self.role, self.kind = rights, role, kind
        self.campaigns, self.asked, self.down, self.status = [], [], None, "draft"
        self.list_gone = self.leaves_out = self.refuses = self.ignores_tags = False
        self.of_list = ["list:get"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append((request.method, request.url.path))
        if self.down:
            if isinstance(self.down, Exception):
                raise self.down
            return httpx.Response(self.down, json={"message": "no template for bob@example.com"})
        assert request.headers["authorization"] == "token apex:secret-token"
        path, data = request.url.path, None
        if path == "/api/profile":
            data = {"id": 3, "username": "apex", "type": self.kind,
                    "user_role": {"id": self.role, "name": "APEX", "permissions": self.rights},
                    "list_role": {"id": 9, "name": "APEX lists", "lists": [{"id": 3, "name": "x", "permissions": self.of_list}]}}
        elif path == "/api/lists/3" and not self.list_gone:
            data = {"id": 3, "name": "Gear Tales weekly", "status": "active", "subscriber_count": 12}
        elif path == "/api/campaigns" and request.method == "GET":
            found = [c for c in self.campaigns if self.ignores_tags or request.url.params["tag"] in c["tags"]]
            data = {"results": found, "total": len(found)}
        elif path == "/api/campaigns" and self.refuses:
            return httpx.Response(400, json={"message": "no template for bob@example.com"})
        elif path == "/api/campaigns" and request.method == "POST":
            sent = json.loads(request.content)
            self.campaigns.append({**sent, "id": 40 + len(self.campaigns), "status": self.status, "send_at": None,
                                   "lists": [{"id": n, "name": "Gear Tales weekly"} for n in sent["lists"] if not self.leaves_out]})
            data = self.campaigns[-1]
        return httpx.Response(200, json={"data": data}) if data else httpx.Response(403, json={"message": "no"})

    def open(self) -> listmonk.Listmonk:
        return listmonk.Listmonk(httpx.MockTransport(self))


class Model:
    def __init__(self, *answers, error=None):
        self.answers, self.error, self.asked = list(answers) or [answer()], error, []

    async def complete(self, system, user, **options):
        self.asked.append((system, user, options))
        if self.error:
            raise self.error
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def answer(**changes) -> str:
    return json.dumps({"subject": "Badgers after dark and perch under ice",
                       "intro": "This issue has badgers after dark. It also has perch under ice.",
                       "lines": [{"page": 1, "text": "Learn when badgers leave the sett."},
                                 {"page": 2, "text": "See which small jigs work in cold water."}],
                       "news": [], **changes})


@pytest.fixture
def on(monkeypatch):
    settings = get_settings()
    for name, value in (("listmonk_api_user", "apex"), ("listmonk_api_token", "secret-token"),
                        ("newsletter_lists", "GGD=3")):
        monkeypatch.setattr(settings, name, value)
    return settings


async def live(client, db, key="GGD", **changes) -> dict:
    made = (await client.post("/api/projects", json={"name": "Gear Tales", "type": "content-engine", "key": key,
                                                     "stage": "live"})).json()
    for column, value in {"short_description": "Stories for hunters", "goal": "1000 visitors a day",
                          "live_url": SITE, **changes}.items():
        await db.execute(f"update projects set {column} = $1 where id = $2", value, uuid.UUID(made["id"]))
    return made


async def look(site=None, model=None, lm=None, **options):
    async with (lm or FakeListmonk()).open() as opened:
        return await newsletter.look(model or Model(), (site or two_guides()).reader(), opened, **options)


async def drafted(client) -> list[dict]:
    return (await client.get("/api/ventures/drafts")).json()


def project(**changes) -> Project:
    return Project(**{"key": "GGD", "name": "Gear Tales", "short_description": "Stories for hunters",
                      "live_url": SITE, **changes})


async def new_on(site, leave=frozenset(), source=f"{SITE}/sitemap.xml") -> list[published.Item]:
    return await site.reader().published(project(), source, NOW, leave)


# ── What a site published ─────────────────────────────────────────

async def test_a_sitemaps_new_pages_come_with_their_own_titles():
    site = two_guides()
    items = await new_on(site)
    assert [(i.title, i.about, i.url) for i in items] == [
        ("Badgers after dark", "When badgers leave the sett", f"{SITE}/badger"),
        ("Perch under ice", "Small jigs for cold water", f"{SITE}/perch")]
    assert "/" not in site.asked
    assert [i.title for i in await new_on(two_guides(), leave=frozenset({f"{SITE}/badger"}))] == ["Perch under ice"]


@pytest.mark.parametrize("feed", [
    '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>Gear Tales</title><link>https://tales.example.com</link>'
    '<item><title>Perch &amp;amp; pike</title><atom:link rel="self" href="https://tales.example.com/no"/>'
    '<link>https://tales.example.com/perch</link><description>&lt;p&gt;Cold &lt;b&gt;water&lt;/b&gt;&lt;/p&gt;</description>'
    '<pubDate>{rfc}</pubDate></item></channel></rss>',
    '<feed xmlns="http://www.w3.org/2005/Atom"><title>Gear Tales</title><entry><title type="html">Perch &amp;amp; pike</title>'
    '<link rel="self" href="https://tales.example.com/no"/><link href="https://tales.example.com/perch"/>'
    '<summary>Cold water</summary><published>{iso}</published></entry></feed>'], ids=["rss", "atom"])
async def test_a_feed_needs_no_page_opened(feed):
    site = Site()
    from email.utils import format_datetime
    site.pages["/feed.xml"] = feed.replace("{rfc}", format_datetime(NOW - timedelta(days=2))).replace("{iso}", day(2))
    (item,) = await new_on(site, source=f"{SITE}/feed.xml")
    assert (item.title, item.about, item.url) == ("Perch & pike", "Cold water", f"{SITE}/perch")
    assert site.asked == ["/feed.xml"]


async def test_only_pages_of_the_site_itself_count():
    site = Site()
    site.pages["/sitemap.xml"] = "<urlset>" + "".join(
        f"<url><loc>{url}</loc><lastmod>{day(1)}</lastmod></url>" for url in (
            "https://other.example.com/a", "http://127.0.0.1/b", "http://169.254.169.254/c", "file:///etc/passwd",
            "https://user:pw@tales.example.com/d", "https://www.tales.example.com/e")) \
        + f"<url><loc>{SITE}/old</loc><lastmod>{day(99)}</lastmod></url></urlset>"
    site.pages["/e"] = html("Mine")
    assert [i.url for i in await new_on(site)] == ["https://www.tales.example.com/e"]
    assert site.asked == ["/sitemap.xml", "/e", "/old"]


async def test_an_index_leads_to_its_newest_sitemaps():
    site = two_guides()
    site.pages["/posts.xml"] = site.pages.pop("/sitemap.xml")
    site.pages["/sitemap.xml"] = "<sitemapindex>" + "".join(
        f"<sitemap><loc>{url}</loc><lastmod>{day(ago)}</lastmod></sitemap>" for url, ago in (
            ("https://other.example.com/x.xml", 0), (f"{SITE}/posts.xml", 1))) + "</sitemapindex>"
    assert len(await new_on(site)) == 2


async def test_a_sitemap_that_stamps_every_page_is_not_believed():
    # Each page was "changed" yesterday: only one that says when it was published can be new
    site = Site()
    site.sitemap(("/a", 1, html("New one", published_at=day(2))), ("/b", 1, html("Older", published_at=day(90))),
                 ("/c", 1, html("About us")))
    assert [i.title for i in await new_on(site)] == ["New one"]


async def test_an_old_page_that_was_changed_is_not_new():
    site = Site()
    site.sitemap(("/a", 1, html("Older", published_at=day(90))), ("/old", 99, None))
    assert await new_on(site) == []


@pytest.mark.parametrize("data, title", [
    ('{"@type": "Product", "review": [{"@type": "Review", "datePublished": "OLD"}], "mainEntityOfPage": '
     '{"@type": ["Thing", "BlogPosting"], "datePublished": "NEW"}}', True),
    ('{"@graph": [{"@type": "WebPage", "datePublished": "OLD"}, {"@type": "NewsArticle", "datePublished": "NEW"}]}', True),
    ('{"@type": "Article", "datePublished": "OLD", "related": [{"@type": "Article", "datePublished": "NEW"}]}', False),
    ('{"@type": "WebPage", "datePublished": "NEW"}', True), ('{"@type": "WebPage", "datePublished": "OLD"}', False),
    ('{"comment": {"datePublished": "OLD"}}', True), ('{broken "datePublished": "OLD"', True)],
    ids=["review-first", "graph", "related", "page", "old-page", "comment", "broken"])
async def test_a_pages_own_date_is_its_articles(data, title):
    site = Site()
    data = data.replace("OLD", day(90)).replace("NEW", day(2))
    site.sitemap(("/a", 1, html("Mine").replace("</head>", f'<script type="application/ld+json">{data}</script></head>')),
                 ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == (["Mine"] if title else [])


async def test_a_numbered_address_is_a_page_and_the_home_page_is_none():
    site = Site()
    site.pages["/feed.xml"] = "<rss><channel>" + "".join(
        f"<item><title>{n}</title><link>{SITE}{path}</link><pubDate>{day(1)}</pubDate></item>"
        for n, path in enumerate(("/?p=123", "/?utm_source=p", "/"))) + "</channel></rss>"
    assert [i.url for i in await new_on(site, source=f"{SITE}/feed.xml")] == [f"{SITE}/?p=123"]


async def test_a_page_that_is_not_out_yet_waits():
    site = Site()
    site.sitemap(("/a", 1, html("Next month", published_at=day(-30))), ("/b", 2, html("Out", published_at=day(2))),
                 ("/c", 0, html("Tonight", published_at=day(-0.2))), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Out"]
    site.pages["/feed.xml"] = "<rss><channel>" + "".join(
        f"<item><title>{t}</title><link>{SITE}/{t}</link><pubDate>{day(ago)}</pubDate></item>"
        for t, ago in (("Tonight", -0.2), ("Out", 1))) + "</channel></rss>"
    assert [i.title for i in await new_on(site, source=f"{SITE}/feed.xml")] == ["Out"]


async def test_the_newest_article_comes_before_older_ones_edited_since():
    site = Site()
    site.sitemap(("/a", 0.1, html("Edited today", published_at=day(9))), ("/b", 1, html("Newest", published_at=day(1))),
                 ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Newest", "Edited today"]


async def test_a_title_all_pages_share_is_nobodys():
    site = Site()
    site.sitemap(("/a", 1, html("Same")), ("/b", 2, html("Same")), ("/c", 3, html("Own")), ("/d", 4, 500), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Own"]


async def test_a_page_without_a_date_of_its_own_may_be_an_older_one():
    site = Site()
    site.sitemap(("/a", 1, html("Edited")), ("/old", 99, html("Old")))
    assert [(i.title, i.dated) for i in await new_on(site)] == [("Edited", False)]


@pytest.mark.parametrize("published_at", [2, 90])
async def test_where_articles_have_a_date_a_page_without_one_is_none(published_at):
    site = Site()
    site.sitemap(("/jane", 1, html("About Jane")), ("/b", 2, html("An article", published_at=day(published_at))),
                 ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == (["An article"] if published_at == 2 else [])


async def test_articles_that_were_told_still_say_that_the_site_has_dates():
    site = Site()
    site.sitemap(("/jane", 1, html("About Jane")), ("/b", 2, html("Told", published_at=day(2))), ("/old", 99, None))
    assert await new_on(site, leave=frozenset({f"{SITE}/b"})) == []


async def test_a_lists_date_says_nothing_of_the_articles():
    site = Site()
    site.sitemap(("/perch", 1, html("Perch under ice")), ("/category/fish", 1, html("Fish", published_at=day(1))), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Perch under ice"] and "/category/fish" not in site.asked


async def test_lists_of_articles_are_no_articles():
    site = Site()
    site.sitemap(("/perch", 1, html("Perch under ice")), ("/category/fish", 1, html("Fish")), ("/authors/jane/", 1, html("Jane")),
                 ("/blog/page/2", 1, html("More")), ("/tag/ice", 1, html("Ice")), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Perch under ice"]
    # One with the date of an article it lists is still a list, and an article under it is none
    site.sitemap(("/category/fish", 1, html("Fish", published_at=day(1))), ("/category/fish/pike", 1, html("Pike", published_at=day(1))),
                 ("/author/jane/", 1, html("Jane", published_at=day(1))), ("/blog/page/2/", 1, html("More", published_at=day(1))),
                 ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Pike"]


async def test_most_pages_dated_at_an_update_are_not_believed():
    # One page keeps its own old date, so it is not every page
    site = Site()
    pages = [(f"/p{n}", 1, html(f"Page {chr(97 + n)}")) for n in range(published.MOST_A_DAY + 1)]
    site.sitemap(*pages, ("/old", 99, None))
    with pytest.raises(published.PublishedError, match="Name a feed"):
        await new_on(site)
    site.sitemap(*pages, ("/new", 1, html("New", published_at=day(3))), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["New"]


async def test_two_articles_may_share_a_title():
    site = Site()
    site.sitemap(("/a", 1, html("Field notes", "Ice on the lake")), ("/b", 2, html("Field notes", "Tracks in the snow")),
                 ("/old", 99, None))
    assert [i.about for i in await new_on(site)] == ["Ice on the lake", "Tracks in the snow"]
    site.pages["/feed.xml"] = "<rss><channel>" + "".join(
        f"<item><title>Field notes</title><link>{SITE}/{n}</link><pubDate>{day(n)}</pubDate></item>" for n in (1, 2)) + "</channel></rss>"
    assert [i.url for i in await new_on(site, source=f"{SITE}/feed.xml")] == [f"{SITE}/1", f"{SITE}/2"]


async def test_a_large_sitemap_that_stamps_every_page_needs_a_feed():
    site = Site()
    pages = [(f"/p{n}", 1, html(f"Page {n}", published_at=day(2 if n == 50 else 90))) for n in range(published.MOST_ASKED)]
    site.sitemap(*pages)
    assert [i.title for i in await new_on(site)] == ["Page 50"]  # wherever it stands
    site.sitemap(*pages, ("/more", 1, html("More")))
    with pytest.raises(published.PublishedError, match="Name a feed"):
        await new_on(site)


async def test_a_feed_elsewhere_is_fine_when_its_pages_are_the_sites():
    site = Site()
    feed = "<rss><channel>" + "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{day(1)}</pubDate></item>"
                                      for t, u in (("Mine", f"{SITE}/a"), ("Theirs", "https://feeds.example.net/b"))) + "</channel></rss>"
    site.pages["/ggd.xml"] = feed
    assert [i.title for i in await new_on(site, source="https://feeds.example.net/ggd.xml")] == ["Mine"]
    site.pages["/ggd.xml"] = feed.replace(SITE, "https://other.example.com")
    with pytest.raises(published.PublishedError, match="no pages of tales.example.com"):
        await new_on(site, source="https://feeds.example.net/ggd.xml")


async def test_an_index_without_dates_is_read_whole():
    site = two_guides()
    site.pages["/5.xml"] = site.pages.pop("/sitemap.xml")
    site.pages["/0.xml"] = f"<urlset><url><loc>{SITE}/older</loc><lastmod>{day(300)}</lastmod></url></urlset>"

    def index(n):
        return "<sitemapindex>" + "".join(f"<sitemap><loc>{SITE}/{i}.xml</loc></sitemap>" for i in range(n)) + "</sitemapindex>"
    site.pages["/sitemap.xml"] = index(6)  # 1 to 4 aren't there: the others are read all the same
    assert len(await new_on(site)) == 2
    site.pages["/sitemap.xml"] = index(published.MOST_UNDATED + 1)
    with pytest.raises(published.PublishedError, match="which of its sitemaps are new"):
        await new_on(site)
    del site.pages["/5.xml"], site.pages["/0.xml"]
    site.pages["/sitemap.xml"] = index(1)
    with pytest.raises(published.PublishedError, match="/0.xml: it answers 404"):
        await new_on(site)


async def test_a_page_that_leads_to_another_site_is_not_told():
    site = two_guides()
    reader = site.reader()
    reader.client = httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"location": "https://shop.example.net/deal"})
        if request.url.path == "/badger" else httpx.Response(200, stream=httpx.ByteStream(html("Deal").encode()))
        if request.url.host == "shop.example.net" else site(request)))
    assert [i.title for i in await reader.published(project(), f"{SITE}/sitemap.xml", NOW)] == ["Perch under ice"]


async def test_odd_addresses_cost_only_themselves():
    site = two_guides()
    site.pages["/posts.xml"] = site.pages.pop("/sitemap.xml").replace("</urlset>", "<url><loc>https://[bad/x</loc></url></urlset>")
    site.pages["/sitemap.xml"] = (f"<sitemapindex><sitemap><loc>https://[site]/posts.xml</loc></sitemap><sitemap><loc>{SITE}/posts.xml"
                                  "</loc></sitemap></sitemapindex>")
    assert len(await new_on(site)) == 2


async def test_a_page_with_something_like_a_key_is_left_out():
    site = Site()
    site.sitemap(("/a", 1, html("Setting up", "Use sk-abcdefghijklmnop1234567890")), ("/b", 2, html("Fine")), ("/old", 99, None))
    assert [i.title for i in await new_on(site)] == ["Fine"]


@pytest.mark.parametrize("said, problem", [
    (404, "it answers 404"), ("<html></html>", "no feed or sitemap"), ("not xml", "no feed or sitemap"),
    ('<!DOCTYPE x [<!ENTITY a "aaaa">]><urlset><url><loc>&a;</loc></url></urlset>', "no feed or sitemap"),
    (f"<urlset><url><loc>{SITE}/a</loc></url></urlset>", "gives no dates"),
    ("<urlset>" + " " * published.MOST_BYTES + "</urlset>", "too large")],
    ids=["404", "html", "text", "entities", "no-dates", "large"])
async def test_what_cannot_be_read_says_why(said, problem):
    site = Site()
    site.pages["/sitemap.xml"] = said
    with pytest.raises(published.PublishedError, match=problem):
        await new_on(site)


def test_where_a_project_publishes(on):
    assert published.source_of(project(), on) == f"{SITE}/sitemap.xml"
    assert published.source_of(project(live_url="tales.example.com/home"), on) == f"{SITE}/sitemap.xml"
    for none in (None, "", "http://localhost:3000", "http://192.168.1.4"):
        assert published.source_of(project(live_url=none), on) is None


def test_a_named_feed_wins(on, monkeypatch):
    monkeypatch.setattr(on, "newsletter_pages", f"DCL=https://x.example.com/a,GGD={SITE}/feed.xml?a=b")
    assert published.source_of(project(), on) == f"{SITE}/feed.xml?a=b"


# ── An issue ──────────────────────────────────────────────────────

async def test_an_issue_waits_with_the_sites_own_titles_and_addresses(client, db, on, told):
    await live(client, db)
    model, lm = Model(), FakeListmonk()
    result = await look(model=model, lm=lm)
    (draft,) = await drafted(client)
    assert result.made == {"GGD": draft["key"]}
    assert (draft["kind"], draft["state"], draft["level"]) == ("newsletter", "waiting", "L2")
    assert draft["subject"] == "Badgers after dark and perch under ice"
    assert draft["text"] == (
        "This issue has badgers after dark. It also has perch under ice.\n\n"
        f"## [Badgers after dark]({SITE}/badger)\n\nLearn when badgers leave the sett.\n\n"
        f"## [Perch under ice]({SITE}/perch)\n\nSee which small jigs work in cold water.")
    assert "Gear Tales weekly" in draft["where"] and "draft campaign" in draft["after"]
    assert [s["url"] for s in draft["sources"]] == [f"{SITE}/badger", f"{SITE}/perch"]
    _, asked, options = model.asked[0]
    assert options["sensitive"] is True and options["task_type"] == newsletter.TASK
    assert "1000 visitors" not in asked and "ubscriber" not in asked
    # Nothing is made in Listmonk before he approves, and nobody on the list was looked at
    assert lm.campaigns == [] and {path for _, path in lm.asked} == {"/api/profile", "/api/lists/3"}


async def test_one_a_week_and_none_while_it_waits(client, db, on, told):
    await live(client, db)
    await look()
    (draft,) = await drafted(client)
    assert (await look(asked=True)).none == {"GGD": f"{draft['key']} still waits for you"}
    await client.post(f"/api/approvals/{draft['key']}/reject", json={"note": "Too short"})
    assert (await look()).none == {"GGD": "it had one in the last 7 days"}
    await db.execute("update approval_requests set created_at = created_at - interval '7 days'")
    model = Model()
    # What he turned down can be in the next one, and his reason goes along
    assert (await look(model=model)).made and "- Too short" in model.asked[0][1]
    waiting = next(d for d in await drafted(client) if d["state"] == "waiting")
    await client.post(f"/api/approvals/{waiting['key']}/approve")
    await db.execute("update approval_requests set created_at = created_at - interval '7 days'")
    # What he approved isn't told twice
    assert (await look()).none == {"GGD": "it published nothing new"}


async def test_a_page_line_that_says_too_much_gives_way_to_the_pages_own_words(client, db, on):
    await live(client, db)
    lines = [{"page": 1, "text": "The best 12 badger spots in Texas."}, {"page": 2, "text": "See https://x.example.com"},
             {"page": 9, "text": "No such page."}]
    await look(model=Model(answer(lines=lines)))
    (draft,) = await drafted(client)
    assert "When badgers leave the sett" in draft["text"] and "Small jigs for cold water" in draft["text"]
    assert "Texas" not in draft["text"] and "x.example" not in draft["text"] and "No such" not in draft["text"]


@pytest.mark.parametrize("changes, problem", [
    ({"subject": ""}, "the subject: is empty"), ({"subject": "x" * 90}, "the subject: is too long"),
    ({"intro": "Our 500 readers love badgers."}, "not in the material: 500"),
    ({"intro": "Free badgers after dark."}, "doesn't say this: Free"),
    ({"intro": "Badgers after dark, by Bob Hunter."}, "not in the material: Bob, Hunter"),
    ({"intro": "See www.example.com for badgers."}, "the intro: has an address"),
    ({"intro": "Badgers after dark, at geartales.com."}, "the intro: has an address: geartales.com"),
    ({"subject": "Badgers, from me@geartales.com"}, "the subject: has an address: me@geartales.com"),
    ({"intro": "Hi {{ .Subscriber.Email }}, badgers."}, "the intro: has mark-up"),
    ({"intro": "<b>Badgers</b> after dark."}, "the intro: has mark-up"),
    ({"intro": "1. Badgers after dark."}, "the intro: has mark-up")])
async def test_an_opening_that_fails_twice_means_no_issue(client, db, on, changes, problem):
    await live(client, db)
    model = Model(answer(**changes))
    result = await look(model=model)
    assert problem in model.asked[1][1] and len(model.asked) == 2
    assert result.none["GGD"].startswith("nothing the local model wrote passed") and await drafted(client) == []
    assert (await look(model=Model(answer(**changes), answer()))).made


async def test_changes_are_told_when_a_reader_would_notice(client, db, on, monkeypatch):
    await live(client, db)
    from src.scribe.diff_summary import ChangeSummary

    async def summaries(*_):
        return [ChangeSummary(commit="c" * 40, number=8, title="x", merged_at=NOW, files=1, files_read=1, added=1,
                              deleted=0, headline="The archive has a search box", points=["It looks at titles"], model="m")]
    monkeypatch.setattr(newsletter, "summaries", summaries)
    empty = Site()
    empty.sitemap(("/old", 99, None))
    words = {"subject": "A search box for the archive", "intro": "The archive has a search box.", "lines": []}
    result = await look(empty, Model(answer(**words, news=[])))
    assert result.none == {"GGD": "nothing that changed is something its readers would notice"}
    # News that failed its checks was told to nobody, so it may come again
    await look(model=Model(answer(intro="This issue has badgers after dark.", news=[{"change": 1, "text": "It is 9 times faster."}])))
    (draft,) = await drafted(client)
    assert "New on" not in draft["text"] and [s["label"][:2] for s in draft["sources"]][-1] == "#8"
    await client.post(f"/api/approvals/{draft['key']}/approve")
    await db.execute("update approval_requests set created_at = created_at - interval '7 days'")
    await look(empty, Model(answer(**words, news=[{"change": 1, "text": "It is 9 times faster."},
                                                  {"change": 1, "text": "- You can search the archive by titles."}])))
    draft = next(d for d in await drafted(client) if d["state"] == "waiting")
    assert [s["label"].split(",")[0] for s in draft["sources"]] == ["#8"]
    assert draft["text"] == ("The archive has a search box.\n\n## New on Gear Tales\n\n"
                             "- You can search the archive by titles.")


async def test_a_change_that_an_issue_leaves_out_can_be_in_the_next(client, db, on, monkeypatch):
    await live(client, db)
    from src.scribe.diff_summary import ChangeSummary

    async def summaries(*_):
        return [ChangeSummary(commit=letter * 40, number=n, title="x", merged_at=NOW, files=1, files_read=1, added=1,
                              deleted=0, headline=headline, points=[], model="m")
                for n, (letter, headline) in enumerate((("a", "The archive has a search box"),
                                                        ("b", "Each story has a map")), 1)]
    monkeypatch.setattr(newsletter, "summaries", summaries)
    empty = Site()
    empty.sitemap(("/old", 99, None))
    # The second line tells of the first change: what the map has nothing of is no news about the map
    model = Model(answer(subject="A search box", intro="The archive has a search box.", lines=[], news=[
        {"change": 1, "text": "The archive has a search box."}, {"change": 2, "text": "It is 9 times faster."},
        {"change": 7, "text": "There is more."}]))
    await look(empty, model)
    (draft,) = await drafted(client)
    assert "map" not in draft["text"] and "Change 2 to the site" in model.asked[0][1]
    await client.post(f"/api/approvals/{draft['key']}/approve")
    await db.execute("update approval_requests set created_at = created_at - interval '7 days'")
    model = Model(answer(subject="A map", intro="Each story has a map.", lines=[],
                         news=[{"change": 1, "text": "Each story has a map."}]))
    await look(empty, model)
    assert "search box" not in model.asked[0][1]
    assert "Each story has a map" in next(d for d in await drafted(client) if d["state"] == "waiting")["text"]


@pytest.mark.parametrize("text, same", [
    ("1. Rods & reels", "1\\. Rods & reels"), ("# Top", "\\# Top"), ("- a", "\\- a"),
    ("<script>x</script>", "\\<script\\>x\\</script\\>"), ("[a](b) *c* _d_", "\\[a\\](b) \\*c\\* \\_d\\_"),
    ("{{ .Subscriber.Email }}", "{ { .Subscriber.Email } }"), ("{{{ a }}}} {b}", "{ { { a } } } } {b}"), ("R&amp;D", "R\\&amp;D"), ("3.5 kg", "3.5 kg")])
def test_a_sites_words_are_never_mark_up(text, same):
    assert newsletter.plain(text) == same


def test_an_address_ends_where_it_ends():
    assert newsletter.address("https://a.example/b_(c)?d={{e}}") == "https://a.example/b_%28c%29?d=%7B%7Be%7D%7D"


async def test_trouble_is_told_and_costs_only_that_look(client, db, on):
    await live(client, db)
    on.newsletter_pages = f"GGD={SITE}/feed.xml?key=abc123"
    assert (await look(Site())).none == {"GGD": f"what it published can't be read: {SITE}/feed.xml: it answers 404"}
    on.newsletter_pages = ""
    lm = FakeListmonk()
    lm.down = httpx.ConnectError("no")
    model = Model()
    assert (await look(model=model, lm=lm)).none == {"GGD": "Listmonk doesn't answer (ConnectError)"}
    assert model.asked == []  # no list, no work for the GPU
    assert (await look(model=Model(error=llm.GpuHeldError("the GPU is held")))).stopped == "the GPU is held"
    assert "gave no answer" in (await look(model=Model(error=llm.ProviderError("slow")))).none["GGD"]
    assert await drafted(client) == []


async def test_one_projects_odd_words_cost_only_its_own_issue(client, db, on, monkeypatch):
    await live(client, db)
    monkeypatch.setattr(newsletter, "together", lambda *_: ("sk-abcdefghijklmnop1234567890", []))
    assert (await look()).none == {"GGD": "something in the draft looks like a key or password"}
    monkeypatch.setattr(newsletter, "together", lambda *_: ("x" * 9_000, []))
    assert (await look()).none == {"GGD": "the issue came out too long"}


async def test_pages_without_room_are_counted(client, db, on):
    await live(client, db)
    site = Site()
    site.sitemap(*((f"/p{n}", 1 + n, html(f"Story {chr(97 + n)}")) for n in range(9)), ("/old", 99, None))
    await look(site, Model(answer(subject="Stories", intro="There are stories.")))
    (draft,) = await drafted(client)
    assert draft["why"] == "7 pages are new or changed since the last issue. 2 older ones have no room here."
    assert draft["text"].count("## ") == 7


async def test_a_pause_or_another_run_meanwhile_stops_the_filing(client, db, on, told):
    await live(client, db)

    class Slow(Model):
        async def complete(self, *args, **options):
            await meanwhile()
            return await super().complete(*args, **options)

    async def meanwhile():
        await client.post("/api/control/pause")
    assert (await look(model=Slow())).stopped == "APEX was paused" and await drafted(client) == []
    await client.post("/api/control/resume")

    async def meanwhile():
        await look()
        await client.post(f"/api/approvals/{(await drafted(client))[0]['key']}/reject")
    result = await look(model=Slow())
    assert "was drafted meanwhile" in result.none["GGD"] and len(await drafted(client)) == 1


async def test_an_issue_is_never_filed_under_another_project_with_the_key(client, db, on):
    await live(client, db)

    class Slow(Model):
        async def complete(self, *args, **options):
            # Without its key, which the API keeps for a removed project
            await db.execute("update projects set deleted_at = now(), key = null")
            await live(client, db)
            return await super().complete(*args, **options)
    assert (await look(model=Slow())).none == {"GGD": "it isn't live any more"} and await drafted(client) == []


async def test_only_live_projects_with_a_list(client, db, on):
    await live(client, db, key="DCL")
    await live(client, db, stage="planning")
    assert (await look()) == newsletter.Look()


# ── Into Listmonk ─────────────────────────────────────────────────

async def approved(client, db, told=None) -> dict:
    await live(client, db)
    await look()
    (draft,) = await drafted(client)
    assert (await client.post(f"/api/approvals/{draft['key']}/approve")).status_code == 200
    return draft


async def hand_over(lm) -> int:
    async with lm.open() as opened:
        return await newsletter.hand_over(opened)


async def test_an_approved_issue_becomes_a_draft_campaign_and_no_more(client, db, on, told):
    lm = FakeListmonk()
    assert await hand_over(lm) == 0
    draft = await approved(client, db)
    assert await hand_over(lm) == 1
    (campaign,) = lm.campaigns
    assert (campaign["subject"], campaign["body"], campaign["content_type"]) == (draft["subject"], draft["text"], "markdown")
    assert [one["id"] for one in campaign["lists"]] == [3] and campaign["name"].startswith(f"APEX {draft['key']}: ")
    assert "send_at" not in {k for k, v in campaign.items() if v is not None}
    assert {(method, path) for method, path in lm.asked if method != "GET"} == {("POST", "/api/campaigns")}
    found = await one(client, draft["key"])
    assert found["state"] == "ready"  # that it went out is his to say
    assert found["handed"] == {"words": newsletter.IN_LISTMONK, "problem": None,
                               "url": "https://lists-admin.lazerhal.dev/admin/campaigns/40"}
    assert len(told) == 1 and "start or schedule it yourself" in told[0]
    # Once is enough
    assert await hand_over(lm) == 0 and len(lm.campaigns) == 1 and len(told) == 1
    assert (await client.post(f"/api/approvals/{draft['key']}/outcome", json={"outcome": "ok"})).status_code == 200
    assert (await one(client, draft["key"]))["state"] == "posted"


async def test_a_lost_answer_never_makes_a_second_campaign(client, db, on, told):
    await approved(client, db)
    lm = FakeListmonk()
    await hand_over(lm)
    await db.execute("update approval_requests set proposed_action = proposed_action #- '{draft,handed}'")
    assert await hand_over(lm) == 1 and len(lm.campaigns) == 1


async def test_trouble_is_tried_again_and_told_once(client, db, on, told):
    draft = await approved(client, db)
    lm = FakeListmonk()
    for lm.down in (500, httpx.ConnectError("no"), 502, 500):  # one trouble, whatever it looks like
        assert await hand_over(lm) == 0
    assert len(told) == 1 and "APEX keeps trying" in told[0]
    found = await one(client, draft["key"])
    assert (found["state"], found["handed"]["url"]) == ("ready", None) and "500" in found["handed"]["problem"]
    lm.down = None
    assert await hand_over(lm) == 1 and len(told) == 2
    assert (await one(client, draft["key"]))["handed"]["problem"] is None
    # A hand-over that fails is no failed outreach: its level stays
    assert await db.fetchval("select level from action_levels where type = 'outreach'") == "L2"


async def test_another_campaign_is_never_taken_for_the_issue(client, db, on, told):
    await approved(client, db)
    lm = FakeListmonk()
    lm.campaigns.append({"id": 7, "status": "finished", "lists": [{"id": 3, "name": "x"}], "send_at": None, "tags": ["apex"]})
    lm.ignores_tags = True
    assert await hand_over(lm) == 1 and [c["id"] for c in lm.campaigns] == [7, 41] and "/41" in told[0]


async def test_a_pause_while_listmonk_answers_stops_the_hand_over(client, db, on, told, monkeypatch):
    await approved(client, db)
    lm, asked = FakeListmonk(), listmonk.Listmonk.mailing_list

    async def meanwhile(self, number):
        await client.post("/api/control/pause")
        return await asked(self, number)
    monkeypatch.setattr(listmonk.Listmonk, "mailing_list", meanwhile)
    assert await hand_over(lm) == 0 and lm.campaigns == [] and told == []


async def test_what_telegram_did_not_take_is_sent_again(client, db, on, monkeypatch):
    draft, lm, tried, takes = await approved(client, db), FakeListmonk(), [], False

    async def tell(text):
        tried.append(text)
        return takes
    monkeypatch.setattr(approvals, "tell_owner", tell)
    lm.down = 500
    for _ in range(2):  # a trouble he hasn't heard of yet
        await hand_over(lm)
    assert len(tried) == 2 and "APEX keeps trying" in tried[1]
    lm.down = None
    assert await hand_over(lm) == 1
    asked = len(lm.asked)
    takes = True
    assert await hand_over(lm) == 0 and await hand_over(lm) == 0
    assert len(tried) == 4 and "start or schedule it yourself" in tried[3] and tried[2] == tried[3]
    assert len(lm.campaigns) == 1 and len(lm.asked) == asked
    assert "notice" not in await one(client, draft["key"])


async def test_a_project_deleted_meanwhile_gets_no_campaign(client, db, on, told, monkeypatch):
    await approved(client, db)
    lm, picked = FakeListmonk(), newsletter._approved

    async def then_deleted(session):
        found = await picked(session)
        await db.execute("update projects set deleted_at = now()")
        return found
    monkeypatch.setattr(newsletter, "_approved", then_deleted)
    assert await hand_over(lm) == 0 and lm.campaigns == [] and told == []


async def test_an_address_in_what_listmonk_says_goes_no_further(client, db, on, told):
    draft = await approved(client, db)
    lm = FakeListmonk()
    lm.refuses = True
    await hand_over(lm)
    assert "no template for (an address)" in told[0] and "bob@" not in str(await one(client, draft["key"])) + told[0]


@pytest.mark.parametrize("change", ["update approval_requests set level = 'L1'",
                                    "update approval_requests set status = 'rejected'",
                                    "update approval_requests set outcome = 'ok'",
                                    "update approval_requests set responded_at = now() - interval '31 days'",
                                    "update projects set deleted_at = now()"])
async def test_only_what_he_approved_lately_goes_there(client, db, on, told, change):
    await approved(client, db)
    await db.execute(change)
    lm = FakeListmonk()
    assert await hand_over(lm) == 0 and lm.campaigns == []


async def test_other_drafts_stay_his_to_copy(client, db, on, told):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await drafts.file(session, drafts.Draft(role="cmo", kind="post", where="x", text="Hello"))
    await client.post(f"/api/approvals/A-{req.number}/approve")
    assert await hand_over(FakeListmonk()) == 0
    assert (await one(client, f"A-{req.number}"))["handed"] is None


async def test_what_listmonk_refuses_is_tried_again_each_hour(client, db, on, told):
    draft = await approved(client, db)
    lm = FakeListmonk()
    lm.down = 502
    await hand_over(lm)
    lm.down, lm.refuses = None, True
    assert await hand_over(lm) == 0  # it may be a setting of Listmonk's, which only Hunter can put right
    assert len(told) == 2 and "APEX tries again every hour" in told[1]
    asked = len(lm.asked)
    assert await hand_over(lm) == 0 and len(lm.asked) == asked

    async def an_hour():
        await db.execute("update approval_requests set proposed_action = jsonb_set(proposed_action, '{draft,try_after}', "
                         "to_jsonb(now() - interval '1 minute'))")
    await an_hour()
    assert await hand_over(lm) == 0 and len(lm.asked) > asked and len(told) == 2
    asked = len(lm.asked)
    assert await hand_over(lm) == 0 and len(lm.asked) == asked
    lm.refuses = False
    await an_hour()
    assert await hand_over(lm) == 1 and len(lm.campaigns) == 1 and "start or schedule it yourself" in told[2]
    assert (await one(client, draft["key"]))["handed"]["problem"] is None  # its refusal is gone


async def test_an_issue_approved_when_the_key_is_gone_says_so(client, db, on, told, monkeypatch):
    await approved(client, db)
    monkeypatch.setattr(on, "listmonk_api_token", "")
    for _ in range(2):
        await newsletter.run_handover()
    assert len(told) == 1 and "has no key for it" in told[0]


async def test_a_campaign_that_is_no_draft_is_reported(client, db, on, told):
    draft = await approved(client, db)
    lm = FakeListmonk()
    lm.status = "running"
    await hand_over(lm)
    assert "is running, not a draft. APEX didn't start it" in told[0]
    assert (await one(client, draft["key"]))["handed"]["problem"] == "It is running there, not a draft"


async def test_a_campaign_without_its_list_is_never_called_ready(client, db, on, told):
    draft = await approved(client, db)
    lm = FakeListmonk()
    lm.list_gone = True  # since it was drafted
    assert await hand_over(lm) == 0 and lm.campaigns == []
    assert "could not be put in Listmonk" in told[0]
    lm.list_gone, lm.leaves_out = False, True
    await hand_over(lm)
    assert "not for the list it was drafted for" in told[1]
    assert (await one(client, draft["key"]))["handed"]["problem"].startswith("Its list there is not")


async def test_at_l1_it_is_only_his_to_copy_and_says_so(client, db, on, told):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('outreach', 'L1', 0)")
    await live(client, db)
    await look()
    (draft,) = await drafted(client)
    assert draft["level"] == "L1" and "ready for you to copy" in draft["after"] and "Listmonk" not in draft["after"]
    req = (await client.get(f"/api/approvals/{draft['key']}")).json()
    assert req["description"].endswith("APEX sends and posts nothing itself.")


@pytest.mark.parametrize("lm, problem", [
    (FakeListmonk([*GOOD_KEY, "campaigns:send"]), "may do too much.*campaigns:send"),
    (FakeListmonk([*GOOD_KEY, "subscribers:get"]), "may do too much.*subscribers:get"),
    (FakeListmonk([*GOOD_KEY, "something:new"]), "may do too much.*something:new"),
    (FakeListmonk(["campaigns:get"]), "lacks campaigns:manage"), (FakeListmonk(None), "lacks"),
    (FakeListmonk(role=1), "not an API user of its own"), (FakeListmonk(kind="user"), "not an API user of its own")])
async def test_a_key_that_could_send_or_read_subscribers_is_never_used(on, lm, problem):
    async with lm.open() as opened:
        for ask in (opened.mailing_list(3), opened.find("x"),
                    opened.draft(name="a", subject="b", markdown="c", mailing_list=3, tag="d")):
            with pytest.raises(listmonk.ListmonkError, match=problem):
                await ask
    assert {path for _, path in lm.asked} == {"/api/profile"} and lm.campaigns == []


async def test_a_key_that_may_change_its_list_is_not_used(on):
    lm = FakeListmonk()
    lm.of_list = ["list:get", "list:manage"]
    async with lm.open() as opened:
        with pytest.raises(listmonk.ListmonkError, match="Take away: list:manage"):
            await opened.mailing_list(3)


async def test_a_key_with_fitting_rights_is_used(on):
    async with FakeListmonk([*GOOD_KEY, "campaigns:get_all", "lists:get_all"]).open() as opened:
        assert (await opened.mailing_list(3)).name == "Gear Tales weekly"
        with pytest.raises(listmonk.ListmonkError, match="refuses"):
            await opened.mailing_list(4)


# ── The jobs, the page and Telegram ───────────────────────────────

async def test_the_jobs_do_nothing_until_set_up_or_while_paused(client, db, monkeypatch):
    from src.scheduler.jobs import SKIPPED
    assert await newsletter.run_job() == SKIPPED and await newsletter.run_handover() == SKIPPED
    for name, value in (("listmonk_api_user", "apex"), ("listmonk_api_token", "t"), ("newsletter_lists", "GGD=3")):
        monkeypatch.setattr(get_settings(), name, value)
    await client.post("/api/control/pause", json={})
    assert await newsletter.run_job() == SKIPPED and await newsletter.run_handover() == SKIPPED


async def test_the_jobs_end_to_end(client, db, on, told, monkeypatch):
    await live(client, db)
    site, lm = two_guides(), FakeListmonk()
    monkeypatch.setattr(newsletter, "_model", lambda: Model())
    monkeypatch.setattr(newsletter, "Listmonk", lambda: lm.open())
    monkeypatch.setattr(published, "make_client", lambda proxy: site.reader().client)
    assert await newsletter.run_job() is None
    (draft,) = await drafted(client)
    lines = [line["text"] for line in role_of(await page(client), "cmo")["lines"]]
    assert f"GGD: newsletter {draft['key']} drafted at the last look." in lines
    await client.post(f"/api/approvals/{draft['key']}/approve")
    assert await newsletter.run_handover() is None and len(lm.campaigns) == 1
    from src.scheduler.jobs import JOBS, SKIPPED
    assert await newsletter.run_handover() == SKIPPED and len(lm.campaigns) == 1
    assert {"ventures-newsletter", "ventures-handover"} <= {job.id for job in JOBS}


async def test_the_page_says_when_newsletters_are_off(client):
    lines = [line["text"] for line in role_of(await page(client), "cmo")["lines"]]
    assert any(line.startswith("Newsletters are off until") for line in lines)


def test_austin_says_where_it_is():
    from src.telegram_bot import ventures
    draft = {"key": "A-7", "role_name": "CMO", "kind_name": "Newsletter issue", "project_key": "GGD", "state": "ready",
             "where": "Listmonk", "why": "", "sources": [], "version": 1, "subject": "Hello", "text": "Words", "after": "",
             "handed": {"words": "In Listmonk, as a draft campaign", "url": "https://x.example.com/1", "problem": None}}
    about, words = ventures.one(draft)
    assert "In Listmonk, as a draft campaign: https://x.example.com/1" in about and words == "Words"
    assert "Not there" in ventures.one({**draft, "handed": {"words": None, "url": None, "problem": "Not there"}})[0]


def test_what_follows_an_approval_is_said_for_each_kind():
    assert "Listmonk" in CMO.what_follows("newsletter", "L2") and "copy" in CMO.what_follows("post", "L2")
    assert approvals.rules.table_level("outreach.newsletter") == "L2"


# ── Settings ──────────────────────────────────────────────────────

@pytest.mark.parametrize("name, good, bad", [
    ("listmonk_url", ["http://127.0.0.1:8151", "http://localhost:9000/"],
     ["https://lists-admin.lazerhal.dev", "http://192.168.1.4:8151", "http://127.0.0.1:8151@evil.example.com:80", ""]),
    ("listmonk_page", ["https://lists.example.com/"], ["javascript:alert(1)", "https://a.example.com/b"]),
    ("listmonk_api_token", ["", "aB3_x-9"], ["two words", "a\nb"]),
    ("newsletter_lists", ["", "GGD=3, DCL=4"], ["GGD", "GGD=0", "GGD=3,DCL=3", "GGD=3,GGD=4", "ggd=3"]),
    ("newsletter_pages", ["", "GGD=https://a.example.com/feed?x=1"], ["GGD=a.example.com", "GGD=ftp://a", "GGD=https://a b"])])
def test_the_settings_take_only_what_fits(name, good, bad):
    for value in good:
        getattr(Settings(**{name: value}), name)
    for value in bad:
        with pytest.raises(ValueError, match=name.upper()):
            Settings(**{name: value})
