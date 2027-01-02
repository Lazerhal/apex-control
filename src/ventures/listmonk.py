"""Puts a newsletter in Listmonk as a draft campaign. It can do nothing else there.

    .venv/bin/python -m src.ventures.listmonk   # what APEX's key may do, and the lists it is set to

Starting a campaign is Hunter's click in Listmonk, and that isn't left to this code alone. Listmonk
has a right of its own for it (campaigns:send), which APEX's key is not given, and a key that has
it, or anything else beyond MAY, is refused here before it is used. So is one that could read
subscribers, or change a list: what APEX reads of a list is its name, never who is on it.

Listmonk is asked on this PC only (infra/listmonk's admin port). Nothing it answers is logged.
"""
import asyncio
import re
import sys
from dataclasses import dataclass

import httpx

from src.config import get_settings
from src.service_ingest.targets import pairs

TIMEOUT = httpx.Timeout(20, connect=5)
NEEDS = frozenset({"campaigns:get", "campaigns:manage"})
# What the key may have. The two more only show it other lists and campaigns
MAY = NEEDS | {"campaigns:get_all", "lists:get_all"}
ADDRESS = re.compile(r"[^\s@<>\"]+@[^\s@<>\"]+")


class ListmonkError(Exception):
    """Listmonk can't be used just now. The message is for Hunter, and holds no address or key."""

    def __init__(self, message: str, final: bool = False):
        super().__init__(message)
        self.final = final  # it said no to this campaign: only its settings or other words change that


@dataclass(frozen=True)
class MailingList:
    id: int
    name: str


@dataclass(frozen=True)
class Campaign:
    id: int
    status: str
    lists: tuple[int, ...]
    send_at: str | None

    @property
    def only_a_draft(self) -> bool:
        return self.status == "draft" and not self.send_at


def lists_of(settings) -> dict[str, int]:
    """Each project's list in Listmonk (NEWSLETTER_LISTS). Empty until the key is set too."""
    if not (settings.listmonk_api_user and settings.listmonk_api_token):
        return {}
    return {key.upper(): int(number) for key, number in pairs(settings.newsletter_lists)}


def page_of(campaign: int) -> str:
    return f"{get_settings().listmonk_page}/admin/campaigns/{campaign}"


class Listmonk:
    """One look at Listmonk, for `async with`. transport: for tests."""

    def __init__(self, transport=None):
        settings = get_settings()
        self.client = httpx.AsyncClient(
            base_url=settings.listmonk_url, timeout=TIMEOUT, transport=transport, trust_env=False,
            headers={"Authorization": f"token {settings.listmonk_api_user}:{settings.listmonk_api_token}"})
        self.checked = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def _ask(self, method: str, path: str, **options):
        try:
            async with asyncio.timeout(30):
                answer = await self.client.request(method, path, **options)
        except (httpx.HTTPError, TimeoutError) as e:
            raise ListmonkError(f"Listmonk doesn't answer ({type(e).__name__})") from None
        if answer.status_code in (401, 403):
            raise ListmonkError("Listmonk refuses APEX's key, or the key may not do this")
        try:
            body = answer.json()
        except ValueError:
            body = None
        if answer.status_code != 200 or not isinstance(body, dict):
            said = body.get("message") if isinstance(body, dict) and answer.status_code == 400 else None
            # About the campaign that was sent. Should an address ever be in it, it stays there
            said = ADDRESS.sub("(an address)", " ".join(str(said).split()))[:200] if said else ""
            raise ListmonkError(f"Listmonk answered {answer.status_code}" + (f": {said}" if said else ""),
                                final=method == "POST" and answer.status_code == 400)
        return body.get("data")

    async def rights(self) -> frozenset[str]:
        """What the key may do. ListmonkError when that is too much or too little."""
        try:
            profile = await self._ask("GET", "/api/profile")
            kind, role = profile["type"], profile["user_role"]
            number, rights = role["id"], frozenset(role["permissions"] or ())
            of_lists = {right for one in ((profile.get("list_role") or {}).get("lists") or ())
                        for right in one["permissions"]}
        except (KeyError, TypeError, AttributeError):
            raise ListmonkError("Listmonk didn't say what APEX's key may do, so it isn't used") from None
        if kind != "api" or number == 1:  # 1: the super admin, who may do all without it being listed
            raise ListmonkError("the key in LISTMONK_API_USER is not an API user of its own with few rights, "
                                "so it isn't used (README: Newsletters)")
        if more := sorted((rights - MAY) | (of_lists - {"list:get"})):
            raise ListmonkError(f"APEX's key in Listmonk may do too much, so it isn't used. Take away: "
                                f"{', '.join(more)}")
        if less := sorted(NEEDS - rights):
            raise ListmonkError(f"APEX's key in Listmonk lacks {', '.join(less)}")
        self.checked = True
        return rights

    async def _ready(self) -> None:
        if not self.checked:
            await self.rights()

    async def mailing_list(self, number: int) -> MailingList:
        await self._ready()
        found = await self._ask("GET", f"/api/lists/{int(number)}")
        try:
            if found["status"] != "active":
                raise ListmonkError(f"the list {number} in Listmonk is {found['status']}")
            return MailingList(int(found["id"]), " ".join(str(found["name"]).split())[:100])
        except (KeyError, TypeError, ValueError):
            raise ListmonkError(f"Listmonk didn't describe the list {number}") from None

    async def find(self, tag: str) -> Campaign | None:
        """The campaign with this tag, if there is one."""
        await self._ready()
        found = await self._ask("GET", "/api/campaigns", params={"tag": tag, "no_body": "true"})
        try:
            # Listmonk 6.2.0 looks for the tag itself. Should another version not, no other campaign is taken for it
            return next((_campaign(one) for one in found["results"] if tag in one["tags"]), None)
        except (KeyError, TypeError):
            raise ListmonkError("Listmonk didn't list its campaigns") from None

    async def draft(self, *, name: str, subject: str, markdown: str, mailing_list: int, tag: str) -> Campaign:
        """A new campaign for the list. Listmonk makes each one as a draft; there is no time to send it
        in what it gets, nor a sender: that is Listmonk's own default."""
        await self._ready()
        return _campaign(await self._ask("POST", "/api/campaigns", json={
            "name": name, "subject": subject, "lists": [mailing_list], "type": "regular",
            "content_type": "markdown", "body": markdown, "messenger": "email", "tags": ["apex", tag]}))


def _campaign(found) -> Campaign:
    try:
        return Campaign(int(found["id"]), str(found["status"]),
                        tuple(int(one["id"]) for one in found["lists"]), found.get("send_at"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ListmonkError("Listmonk didn't describe the campaign") from None


async def _main() -> int:
    lists = lists_of(get_settings())
    if not lists:
        print("Newsletters are off: set LISTMONK_API_USER, LISTMONK_API_TOKEN and NEWSLETTER_LISTS "
              "(README: Newsletters).")
        return 1
    wrong = False
    try:
        async with Listmonk() as listmonk:
            print(f"APEX's key may: {', '.join(sorted(await listmonk.rights()))}. It can't start a campaign "
                  "or read subscribers.")
            for key, number in lists.items():
                try:
                    print(f"{key}: {(await listmonk.mailing_list(number)).name} (list {number})")
                except ListmonkError as e:
                    print(f"{key}: {e}", file=sys.stderr)
                    wrong = True
    except ListmonkError as e:
        print(f"Not ready: {e}.", file=sys.stderr)
        return 1
    return int(wrong)


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
