"""What Claude's models cost at the API's list price, and which cheaper ones could take a model's work.

The credit watchdog (src/ledger/watchdog.py) uses it for two things: what Claude Code's tokens
would have cost (nothing extra is paid for them on a plan), and what a cheaper model would save.

The prices are Anthropic's own, read on PRICES_READ from PRICES_URL. They are only here: when they
change, or a model comes out, change this file. A model that isn't here has no price, never a
guessed one.
"""
import re
from dataclasses import dataclass
from datetime import date

PRICES_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_READ = date(2026, 12, 30)

# Models from 4.7 on count about this many times the tokens for the same text (Anthropic's
# pricing page), so a cheaper token there is not all saving for one that comes from before
NEW_TOKENIZER = 1.3
# Claude Haiku 5.5 costs more for a request whose prompt (cached parts too) is over this
LONG_PROMPT_TOKENS = 100_000


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""
    tier: str
    input: float
    output: float
    cache_read: float
    cache_write: float  # the 5-minute cache's. A 1-hour write costs more, and the logs don't say
    new_tokenizer: bool = True
    long: "Price | None" = None  # its prices for a prompt over LONG_PROMPT_TOKENS


def _price(tier: str, input: float, output: float, cache_read: float, **more) -> Price:
    return Price(tier, input, output, cache_read, cache_write=input * 1.25, **more)


# Dearest tier first: a model's cheaper routes are the newest of its own tier and of the next one
TIERS = ("fable", "opus", "sonnet", "haiku")
NEWEST = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6",
          "haiku": "claude-haiku-5-5"}

PRICES = {
    "claude-fable-5-2": _price("fable", 8, 40, 0.20),
    "claude-fable-5-1": _price("fable", 10, 50, 0.25),
    "claude-fable-5": _price("fable", 10, 50, 1.00),
    "claude-mythos-5-2": _price("fable", 8, 40, 0.20),
    "claude-mythos-5-1": _price("fable", 10, 50, 0.25),
    "claude-mythos-5": _price("fable", 10, 50, 1.00),
    "claude-opus-5-6": _price("opus", 4, 20, 0.20),
    "claude-opus-5-5": _price("opus", 4, 20, 0.20),
    "claude-opus-5": _price("opus", 5, 25, 0.50),
    "claude-opus-4-8": _price("opus", 5, 25, 0.50),
    "claude-opus-4-7": _price("opus", 5, 25, 0.50),
    "claude-opus-4-6": _price("opus", 5, 25, 0.50, new_tokenizer=False),
    "claude-opus-4-5": _price("opus", 5, 25, 0.50, new_tokenizer=False),
    "claude-opus-4-1": _price("opus", 15, 75, 1.50, new_tokenizer=False),
    "claude-opus-4": _price("opus", 15, 75, 1.50, new_tokenizer=False),
    "claude-sonnet-5-6": _price("sonnet", 2, 10, 0.10),
    "claude-sonnet-5-5": _price("sonnet", 2, 10, 0.10),
    "claude-sonnet-5": _price("sonnet", 2, 10, 0.20),
    "claude-sonnet-4-6": _price("sonnet", 3, 15, 0.30, new_tokenizer=False),
    "claude-sonnet-4-5": _price("sonnet", 3, 15, 0.30, new_tokenizer=False),
    "claude-sonnet-4": _price("sonnet", 3, 15, 0.30, new_tokenizer=False),
    "claude-haiku-5-5": _price("haiku", 0.10, 0.50, 0.01, long=_price("haiku", 0.50, 2.50, 0.05)),
    "claude-haiku-4-5": _price("haiku", 1, 5, 0.10, new_tokenizer=False),
}


@dataclass(frozen=True)
class Tokens:
    """Tokens of requests of one kind: with prompts over LONG_PROMPT_TOKENS (long), or not."""
    input: int = 0  # not read from the cache
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    long: bool = False
    long_recounted: bool = False  # over it only once a new tokenizer counts them

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


def model_id(name: str | None) -> str:
    """The model's own id: without a provider before it, a date after it ("claude-haiku-4-5-
    20251001"), Claude 4's other name ("claude-sonnet-4-0") or Claude Code's mark for a long context
    ("claude-opus-5-6[1m]")."""
    name = (name or "").strip().lower().rsplit("/", 1)[-1]
    name = re.sub(r"\[[^\]]*\]$", "", name)
    return re.sub(r"(-\d{8}|(?<=-4)-0)$", "", name)


def price_of(name: str | None) -> Price | None:
    return PRICES.get(model_id(name))


def cost(price: Price, parts: list[Tokens], times: float = 1.0) -> float:
    """What these tokens cost at list price. times: that many times the tokens (NEW_TOKENIZER, for
    the ones an older model counted)."""
    total = 0.0
    for t in parts:
        long = t.long or (times > 1 and t.long_recounted)
        p = price.long if long and price.long else price
        total += (t.input * p.input + t.output * p.output + t.cache_read * p.cache_read
                  + t.cache_write * p.cache_write)
    return total * times / 1_000_000


def share_left(name: str, to: str, parts: list[Tokens] | None = None) -> float | None:
    """What part of the model's cost is left when `to` does the same work (0.5: half). From the
    tokens it used when they are known; else from the two input prices, since every Claude model's
    output costs five times its input (what is read from the cache can then save another part:
    those prices have ratios of their own). None when either has no price."""
    old, new = price_of(name), price_of(to)
    if old is None or new is None:
        return None
    times = NEW_TOKENIZER if new.new_tokenizer and not old.new_tokenizer else 1.0
    if parts and (before := cost(old, parts)) > 0:
        return cost(new, parts, times) / before
    return new.input * times / old.input


def cheaper(name: str) -> list[str]:
    """The models worth trying for this one's work: the newest of its own tier, then the newest of
    the next tier down. Which of them costs less, and by how much, is share_left's to say."""
    price = price_of(name)
    if price is None:
        return []
    own = TIERS.index(price.tier)
    return [NEWEST[tier] for tier in TIERS[own:own + 2] if NEWEST[tier] != model_id(name)]
