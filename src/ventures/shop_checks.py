"""Whether a sentence of the CRO role's draft rests on something Hunter said (shop_words.py asks).

Two texts speak for the shop: the facts he wrote down, and what he typed for this message. A message he
approved before counts too, but for what it only repeated of the other side's words. What they wrote says
only what they want. What he rules out ("no titanium", "don't take the job") backs nothing.

The rule is to mark whatever can't be told. A sentence is one of three kinds:

- a report repeats what they said ("you asked for 40 by March 3"). Its figures and words have to be theirs or his
- a question to them may name anything but a price, a time or a number from nowhere
- everything else is a claim. Each price, time, number, process and material in it has to be his, and so does
  each other word that isn't in PLAIN, a short list of words that promise nothing

On top of that, a yes to the job needs his yes, and a no his no, in any kind of sentence. All of it goes by words.
Two facts that are each true can still be put together into one that isn't ("we weld" and "we use titanium"), so
the draft is his to read whole.
"""
import re
from dataclasses import dataclass, replace
from typing import Literal

from src.scribe.diff_summary import LINK, Known
from src.ventures import drafts
from src.ventures.promotion import ADDRESS, NAME, NOT_NAMES
from src.ventures.shop import Ask, Facts

Kind = Literal["report", "question", "claim"]


def _words(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


# ── Numbers, prices and times ─────────────────────────────────────

_ONES = {word: n for n, word in enumerate(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen"
    " eighteen nineteen".split(), 1)}
_TENS = {word: n * 10 for n, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_TIMES = {"dozen": 12, "hundred": 100, "thousand": 1_000, "grand": 1_000}
_NUMBER_WORD = "|".join([*_ONES, *_TENS, *_TIMES])
_IN_WORDS = _words(rf"\b(?:an? )?(?:{_NUMBER_WORD})\b(?:[ -](?:and )?(?:{_NUMBER_WORD})\b)*")
_SCALED = _words(r"(?<![\d.])(\d+(?:,\d{3})*(?:\.\d+)?)(?:\s?(k)\b| (dozen|hundred|thousand|grand)\b)")
NUMBER = re.compile(r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|(?<!\d)\.\d+")
MONEY = _words(rf"(?:\$|\bUSD\s?)\s?({NUMBER.pattern})|({NUMBER.pattern})\s?(?:dollars?|bucks|USD|cents)\b")
UNIT = r"(hour|day|week|month|year|minute|inch|inches|mm|cm|thou|tenths|feet|foot|ft|lb|pound|percent|%)"
MEASURE = _words(rf"({NUMBER.pattern})(?:\s?(?:-|–|to|or)\s?({NUMBER.pattern}))?[\s-]?"
                 rf"(?:business |working |calendar |full )?{UNIT}s?(?!\w)")
SAME_UNIT = {"inches": "inch", "foot": "ft", "feet": "ft", "pound": "lb", "%": "percent"}
# "One" is a number only where it counts something that binds: one week, but not "one question"
_COUNTED = _words(rf"[\s-](?:business |working |calendar |full )?(?:{UNIT[1:-1].replace('|%', '')}|dollar)s?\b")
_ORDINAL = _words(r"(?<=\d)(?:st|nd|rd|th)\b")
_MONTH = r"(?:january|february|april|june|july|august|september|october|november|december)"
WHEN = _words(
    r"\b(?:today|tonight|tomorrow|(?:this|next|end of(?: the| this| next)?|by the|later this) (?:week|month|year|quarter"
    r"|spring|summer|fall|winter|weekend)|weekends?|same[- ]day|next[- ]day|overnight|asap|right away|immediately"
    r"|(?:few|couple(?: of)?|several) (?:hours|days|weeks|months)"
    r"|a (?:day|week|month)|mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?"
    rf"|{_MONTH}(?: \d{{1,2}}\b)?|(?:march|may|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.? \d{{1,2}}"
    r"|(?:by|on|before|until) the \d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b")


def _n(text: str) -> str:
    value = text.replace(",", "")
    value = f"0{value}" if value.startswith(".") else value
    return value.rstrip("0").rstrip(".") if "." in value else value


def _value(found: re.Match) -> str:
    """Two hundred as 200. "One" and "a" alone stay, but for "one week"."""
    said = [w for w in re.split(r"[ -]+", found[0].lower()) if w not in ("a", "an", "and")]
    if said == ["one"] and not _COUNTED.match(found.string, found.end()):
        return found[0]
    total = now = 0
    for word in said:
        if word in _TIMES:
            now = (now or 1) * _TIMES[word]
            if _TIMES[word] == 1_000:
                total, now = total + now, 0
        else:
            now += _ONES.get(word) or _TENS[word]
    return str(total + now)


def digits(text: str) -> str:
    """Two weeks as 2 weeks, $1.2k as $1200 and March 3rd as March 3, so that ways of writing it are the same."""
    text = _ORDINAL.sub("", text.replace("’", "'"))
    text = _SCALED.sub(lambda m: _n(f"{float(m[1].replace(',', '')) * _TIMES.get((m[3] or '').lower(), 1_000):.2f}"), text)
    return re.sub(r"\bhalf\b", "0.5", re.sub(r"\btwice\b", "2", _IN_WORDS.sub(_value, text)))


# ── Other words that bind ─────────────────────────────────────────

# What a shop may be able to do, have or work with. By the start of the word: weld, welding, welded
ABILITY = _words(
    r"\b(anodi[sz]|weld|heat[- ]?treat|powder[- ]?coat|plating|plated|turning|lathe|mill(?=s?\b|ing|ed)|grind|edm\b|laser"
    r"|water[- ]?jet|plasma|sheet[- ]metal|3d[- ]print|casting|forging|axis|broach|prototyp|production|fixtur|assembl"
    r"|deburr|alumin|steel|stainless|titanium|brass|bronze|copper|plastic|delrin|acetal|nylon|peek"
    r"|inconel|carbon fib|cast iron|wood|iso\b|as9|itar|certif|inspect|cmm\b|toleranc|in[- ]house|warrant|insur|licen[sc]"
    r"|deliver|shipp?|pick[- ]?up|on[- ]site|install|repair)\w*")
PRAISE = _words(
    r"\b(?:best|leading|top[- ]rated|number one|award\w*|trusted|loved|proven|guarantee\w*|free|discount\w*|cheap\w*|afford\w*"
    r"|competitive\w*|low(?:er|est)? (?:price|cost)s?|fair prices?|money[- ]back|testimonials?|unbeatable|premium|experts?"
    r"|expertise|experienced?|state[- ]of[- ]the[- ]art|world[- ]class|(?:high[- ])?quality|high[- ]precision|fast|quick"
    r"|rush|speciali[sz]\w*|reliab\w*|reputation|(?:our|other|many) (?:customers?|clients?)|everyone|years)\b")

# ── What is ruled out ─────────────────────────────────────────────

# No denial at all: "without trouble", "no problem", "not only"
_IDIOM = _words(r"\b(?:(?:no|not an?|without|isn't an?|won't be an?)(?: any| much| big)? (?:problems?|trouble|issues?|doubt|hesitation|delay"
                r"|sweat|worries|fuss)|not (?:only|just|merely)|(?:do|does)n't (?:only|just|merely)|can't wait|no later than)\b")
_NO = (r"\b(?:no|not|never|nor|neither|without|except|cannot|unable|don't|doesn't|didn't|can't|won't|wouldn't|couldn't|shouldn't"
       r"|isn't|aren't|ain't|stop|avoid|refuse|decline)\b")
# In his words it reaches far, in a draft's only to the next comma: what can't be told then backs nothing
_HIS_NO = _words(rf"{_NO}(?:(?!\bbut\b|\bonly\b|, ?(?:but|yes|we|i|it|just|\$|\d))[^.;\n])*")
_NO_PART = _words(rf"{_NO}(?:(?!\b(?:but|and|only|so|because)\b)[^.,;:\n])*")

# ── Yes and no to the job ─────────────────────────────────────────

_IT = r"(?:it|them|this|these|those|that|ones?(?!-| (?:question|thing|more|other|last)\b)|your|all|everything|both|the (?:parts?|jobs?|pieces?|brackets?|orders?|work|run|batch))"
_DO = (r"(?:do|make|build|machine|mill|turn|handle|produce|manufacture|fabricate|run|hold|meet|deliver|ship|fix|repair|start|begin"
       r"|finish|complete|cut|weld|accept)")
_YES_WORD = r"(?:yes|yep|yeah|sure|absolutely|definitely|certainly|of course|no problem|not a problem|no trouble|no worries)"
AGREES = _words(
    rf"\b(?:we|i)(?:'(?:ll|d|re|m)| \w+){{0,4}}? (?:{_DO}|take on|take {_IT}|get {_IT}|have {_IT}|send {_IT}|do business)\b(?! sure\b)"
    rf"|\b(?:happy|glad|able|ready|pleased|love) to (?:{_DO}|take|have {_IT}|get)\b(?! a (?:look|call))"
    r"|\b(?:can|could|will|'ll|to) help (?:you )?(?:out|with)\b"
    rf"|(?<!\bonce )(?<!\bwhen )(?<!\bif )\byou(?:'ll| will| can| should| would)? (?:have|get|receive|expect|count on|pick up) {_IT}\b"
    rf"|\b{_IT}(?: \w+)?(?:'ll| will| can| would| should)? (?:be |get )?(?:done|made|machined|ready|finished|delivered|shipped|works?|is fine)\b"
    r"|\b(?:\w+day|date|time|price|budget|quantity) (?:works?|is fine|is ok(?:ay)?)\b"
    rf"|\b(?:doable|sounds good|count on us|deal|consider it|take (?:good )?care of|let's|on us|on the house|(?:is|are) ours|why not|have (?:the )?(?:time|room|space|capacity))\b|\b{_YES_WORD}\b")
THEIR_JOB = _words(rf"\b(?:{_IT}|for you|you)\b|\b(?:\w+day|date|time|price|budget|quantity) (?:works?|is)\b"
                   rf"|\b(?:doable|sounds good|deal|ours|why not|have|let's|on us|on the house)\b|\b{_YES_WORD}\b")
DECLINES = _words(rf"{_NO}(?: \w+){{0,2}}? (?:{_DO}|take|help)\b.*\b{_IT}\b|{_NO}(?: \w+){{0,2}}? (?:{_DO}|help)\s*\Z")
# A yes that is worded as a no
_NO_TROUBLE = _words(r"\b(?:(?:no|not an?|without|won't be an?)(?: any| much| big)? (?:problems?|trouble|issues?|worries|sweat|doubt)|why not|can't wait)\b")
OWN_YES = _words(rf"\b(?:yes|yep|yeah|go ahead|accept|(?:happy|glad|able) to (?:{_DO}|take|help)|(?:can|will|'ll) do {_IT}"
                 rf"|(?:we|i)(?: can| will|'ll|'d)(?: \w+)? (?:{_DO}|take|have {_IT}|get {_IT})|take (?:{_IT}|the job))\b|^\W*(?:sure|ok(?:ay)?)\b(?! with\b)")
# A part of what he typed that is about the job, and says no or isn't sure
_ABOUT_JOB = _words(rf"\b(?:{_DO}|take|help|jobs?|yes|say|promise|agree|commit|sure|able|{_IT})\b")
_UNSURE = _words(r"\b(?:if|unless|depends?|until|maybe|might|probably|perhaps|unsure|hopefully|(?:have|need|want) to (?:check|look|see|think)"
                 r"|think about|too busy|pass on|skip|reject|turn (?:\w+ )?down|hold off|wait|stall)\b|\?")
# What he wants to ask them or find out is neither: "ask if we can", "check whether that works"
_TO_ASK = _words(r"\b(?:ask|check|see|know|find out|wonder)\w*(?: \w+)? (?:if|whether|what|how)\b[^.,;\n]*")

# ── The kinds of sentence ─────────────────────────────────────────

# "You asked whether we can" promises nothing
_OPEN = _words(r"\b(?:whether|if) (?:we|i|it|they|that|this) (?:can|could|will|would|are|is|have|do)\b")
REPORT = _words(
    r"\b(?:(?:i|we) (?:understand|see|saw|read|got|received|noticed|know|hear|heard)(?: that)? )?you(?:'ve|'re|'d)?(?: have| had| are| were)?"
    r" (?:asked|ask|asking|said|say|mentioned|wrote|told|needed|need|wanted|want|requested|looking|would like|like|hope|hoping)\b"
    r"|\b(?:thanks|thank you)(?: \w+)? for\b|\b(?:i|we) (?:have |just )?(?:got|received|read|saw|have) your (?:message|note|email|request|drawing|question)\b"
    r"|\b(?:about|regarding|on) your (?:message|note|email|request|question)\b|\b(?:sorry|glad) to hear\b|\bfollowing up on\b")
# What speaks for the shop, or says how things will be. With it a sentence is a claim
_SHOP = _words(r"\b(?:we|i|our|ours|my|mine)\b|\byou(?:'ll| will| can (?:have|expect|count|get|pick))\b|(?<!\bonce )(?<!\bwhen )(?<!\bif )\byou (?:get|receive|have (?:it|them))\b"
               r"|\b(?:will|'ll)\b|\b(?:ready|done|finished|completed|delivered|shipped|made) (?:by|in|on|within|before|for)\b"
               r"|\b(?:prices?|costs?|total|rate) (?:is|are|would|of|comes?)\b|\b(?:that|it|this) (?:is|would be|comes to|runs|takes|costs)\b"
               rf"|\b{_YES_WORD}\b")
_AS_ASKED = _words(r"\bas (?:you|we|i|per|agreed|discussed|requested|promised)\b")
# Neither does a question of when to talk, nor "can you"
_ASKS = _words(r"\b(?:can|could|would|will|do|did|are|have) you\b|\b(?:can|could|should|may|shall) (?:we|i) (?:talk|call|come|see|visit|meet|ask|stop by|have a)\b|\b(?:which|what) \w+ (?:works?|is fine)\b")
_FIRM = _words(r"\b(?:firm|fixed|deadline|need|flexible|room)\b")
# What makes a claim one about work: then a word of theirs in it is no mere topic
_CAN = _words(rf"\b(?:can|could|will|'ll|able|offer|ready|specialize|works?|ours?|{_DO})\b")
_LIGHT = _words(r"(?:\b(?:can|could|will|would)|'ll|'d)(?: then| also)? (?:give|send|tell|let|call|write|look|talk|check|see|need|like|be in touch"
                r"|know|work out|put together|answer|review|go (?:over|through)|follow up|get back|be happy to (?:talk|answer|look|help))\b")
# Polite words that bind nobody
_POLITE = _words(
    r"\b(?:feel free to|toll[- ]free|free to)\b|\bquick (?:note|question|call|chat|look)\b|\bbest (?:way|time|number) to (?:reach|call)\b"
    r"|\b(?:get back to|be in touch with|hear(?:ing)? from|talk(?:ing)? (?:to|with)) you (?:soon|shortly|again)\b|\bgood care\b(?=\s+of yourself)"
    r"|\blook(?:ing)? forward to\b|\bmachine shop\b|\bhave a (?:good|great|nice) (?:day|week|weekend|one)\b|\bhope (?:you are|you're|this finds you) well\b")

# Words of a claim that promise nothing. Everything else in one has to be in Hunter's words
PLAIN = """a an the and or but so as at by for from in into of on onto off out over to up with about after before between than then
there here if when while once where which who whom whose what why how that this these those it its they them their he she
his her i me my mine we us our you your yours is are was were be been being am do does did have has had can could will would
shall should may might must 'll 've 're 'd 'm not no nor only also just too very more most much many some any each every
both all other another few several unfortunately afraid honest honestly still again yet first last next now later ever back
away please thank thanks hi hello hey dear sorry kindly regards ask answer call chat talk speak tell say said hear read
write wrote send sent share attach reply email mail message note phone number text look see saw seen view show review check
find know knew understand mean think thought guess wonder hope like love want wish need let get got give gave go come put
keep take bring use help try move follow meet visit stop reach contact touch discuss explain describe drawing sketch print
photo picture sample model file size dimension measurement quantity detail information info spec question idea part piece
job project order request quote quotation price cost estimate budget figure amount shop owner name business company team
happy glad pleased welcome open easier way time long sense make made possible clear exact rough main full whole step thing
kind type example case side end old new small big own interested curious wondering don't doesn't didn't can't won't wouldn't
couldn't isn't aren't cannot without except unless appreciate based broken material thickness width height length diameter weight one ones whether introduce introduction nearby local around neighbor we'd i'd you'd""".split()


def _stem(word: str) -> str:
    word = re.sub(r"'(?:s|ll|ve|re|d|m)?\Z", "", word.lower())
    for ending in ("ing", "ed", "es", "s", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[:-len(ending)]
            break
    return word[:-1] if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeioulsz" else word


_WORD = re.compile(r"[A-Za-z][A-Za-z'-]*[A-Za-z]|[A-Za-z]")
_PLAIN = frozenset(_stem(word) for word in PLAIN)
# Plain as well in a sentence on what the shop is, but not in one on what they get
_ON_THE_SHOP = frozenset(_stem(word) for word in "work run offer handle build machine".split())
_FOR_THEM = _words(rf"\b(?:you|your|yours|orders?|whole|price|deal|{_IT})\b")
# What goes with his yes
_YES_PLAIN = frozenset(_stem(word) for word in "yes yep sure absolutely definitely certainly course good great fine sound ready done finish"
                       " complete deal problem trouble care works begin able start build run handle".split())


def _stems(text: str) -> frozenset[str]:
    return frozenset(_stem(part) for word in _WORD.findall(text) for part in word.split("-") if part)


@dataclass(frozen=True)
class Said:
    """What a text holds of the things that bind the shop, and all its words."""
    known: Known
    numbers: frozenset[str]
    money: frozenset[str]
    measures: frozenset[tuple[str, str]]
    when: frozenset[str]
    abilities: frozenset[str]
    words: frozenset[str]

    @classmethod
    def of(cls, *texts: str) -> "Said":
        whole = "\n".join(texts).replace("’", "'")
        text, measures = digits(whole), set()
        for first, second, unit in MEASURE.findall(text):
            unit = SAME_UNIT.get(unit.lower(), unit.lower())
            measures |= {(_n(number), unit) for number in (first, second) if number}
        return cls(Known.of(f"{text}\n{whole}"), frozenset(_n(n) for n in NUMBER.findall(text)),
                   frozenset(_n(a or b) for a, b in MONEY.findall(text)), frozenset(measures),
                   frozenset(" ".join(w.lower().replace(".", "").split()) for w in WHEN.findall(text)),
                   frozenset(re.sub(r"[ -]", "", a.lower()) for a in ABILITY.findall(text)), _stems(whole))


def _without_no(text: str) -> tuple[str, str]:
    """What he says, and what he rules out."""
    text = _IDIOM.sub(" ", text.replace("’", "'"))
    return _HIS_NO.sub(" ", text), "\n".join(_HIS_NO.findall(text))


def kind_of(text: str) -> Kind:
    """Of a sentence without marks. Whatever isn't plainly one of the others is a claim."""
    bare = _ASKS.sub(" ", _POLITE.sub(" ", _OPEN.sub(" ", text.replace("’", "'"))))
    if _AS_ASKED.search(bare) or _SHOP.search(REPORT.sub(" ", bare)):
        return "claim"
    if text.rstrip(" \"')").endswith("?"):
        return "question"
    return "report" if REPORT.search(bare) else "claim"


# A promise of the shop's in so many words: then a figure of theirs in it is his as well, once he approved it
_OUR_WORD = _words(rf"\b(?:we|i)(?:'ll| can| will)?(?: \w+)? {_DO}\b|\bour (?:price|cost|total)\b|\b(?:price|cost|total) (?:is|would be|comes to)\b")


def _his(sentence: str, theirs: Said) -> bool:
    """Whether a sentence he approved before speaks for the shop, rather than repeat what they said."""
    if kind_of(sentence) != "claim":
        return False
    said = Said.of(sentence)
    shared = any(getattr(said, part) & getattr(theirs, part) for part in ("numbers", "when", "abilities"))
    return not shared or bool(_OUR_WORD.search(sentence))


@dataclass(frozen=True)
class Ground:
    """What a draft may rest on."""
    own: Said       # what the shop's facts and Hunter say, without what they rule out
    ruled_out: Said
    typed: Said     # only what he typed for this message: a number there may be a price
    theirs: Said    # the other side's words, and who they are
    name: frozenset[str]  # the words of the shop's name and theirs, as they stand. "Works" in one says nothing of work
    yes: bool       # Hunter said that the shop takes the job
    no: bool        # he said that it doesn't

    @classmethod
    def of(cls, ask: Ask, facts: Facts, earlier: str = "", they_had_written: str = "") -> "Ground":
        """earlier: the message he approved before, in answer to they_had_written."""
        before, repeated = [], [ask.theirs, ask.who, they_had_written]
        for piece in sentences(drafts.MARK.sub(" ", earlier).replace("’", "'")):
            (before if _his(piece, Said.of(they_had_written)) else repeated).append(piece)
        own, ruled_out = _without_no("\n".join([*facts.model_dump(exclude={"name", "signature"}).values(), ask.say, *before]))
        say = _TO_ASK.sub(" ", _IDIOM.sub(" ", ask.say.replace("’", "'")))
        parts = [part for part in re.split(r"[.,;\n]|\bbut\b", say) if part.strip()]
        no = any(re.search(_NO, part, re.IGNORECASE) and _ABOUT_JOB.search(part) for part in parts)
        unsure = bool(_UNSURE.search(say))
        said_yes = bool(OWN_YES.search(say)) or any(AGREES.search(p) and THEIR_JOB.search(p) for p in before)
        mine = Said.of(own)
        mine = replace(mine, known=Known.of(f"{mine.known.text}\n{facts.name}"))
        return cls(mine, Said.of(ruled_out), Said.of(_without_no(ask.say)[0]), Said.of(*repeated),
                   frozenset(_WORD.findall(f"{facts.name} {ask.who}")),
                   said_yes and not no and not unsure, no or bool(re.search(r"\b(?:decline|pass on|turn (?:\w+ )?down)\b", say, re.I)))


# A file they sent along is no address: bracket.pdf
_FILE = re.compile(r"\.(?:pdf|ste?p|stl|dxf|dwg|ige?s|sldprt|f3d|3mf|jpe?g|png|docx?|xlsx?)\Z", re.IGNORECASE)
# Words with a capital that are no names
PLAIN_CAPITALS = NOT_NAMES | frozenset("CNC CAD CAM PDF STEP DXF DWG RFQ PO OK FYI PS Hey Dear".split()) | {"I"}


def _addresses(text: str, ground: Ground) -> list[str]:
    found = [a.rstrip(".,;:!?)\"'”’") for a in ADDRESS.findall(text)]
    return [a for a in found if a and not ground.own.known.has(a) and not (_FILE.search(a) and ground.theirs.known.has(a))]


def _names(text: str, ground: Ground) -> list[str]:
    _, _, rest = text.strip(" \"“'-*").partition(" ")
    return [name for word in NAME.findall(WHEN.sub(" ", rest)) if (name := word.removesuffix("'s")) not in PLAIN_CAPITALS
            and not ground.own.known.has(name) and not ground.theirs.known.has(name)]


def wrong_in(sentence: str, ground: Ground) -> list[str]:
    """What in the sentence rests on nothing Hunter said, in words the model can use to do better."""
    text = drafts.MARK.sub(" ", sentence.replace("’", "'"))
    wrong = []
    if (addresses := _addresses(text, ground)) or (LINK.search(text) and not ADDRESS.search(text)):
        wrong.append("write no web or email address that the owner didn't give" + (f": {', '.join(addresses)}" if addresses else ""))
    text = LINK.sub(" ", ADDRESS.sub(" ", text))  # what is in one is no number or name of its own
    text = _POLITE.sub(" ", text)
    kind, own, theirs = kind_of(text), ground.own, ground.theirs
    # "Whether we can do it by March 3 is [fill in: ...]": left open, as it should be
    if left_open := bool(drafts.MARK.search(sentence) and re.match(r"\W*whether\b[^,;]*\Z", text, re.IGNORECASE)):
        kind = "report"
    plain = _IDIOM.sub(" ", text)
    says, denies = _NO_PART.sub(" ", plain), " ".join(_NO_PART.findall(plain))
    said, denied = Said.of(says), Said.of(denies)

    def loose(part: str, as_theirs: bool, *more: frozenset) -> list:
        """What nobody backs, in what the sentence says and in what it denies ("no more than $900")."""
        mine = getattr(own, part).union(*more)
        return sorted((getattr(said, part) - mine - (getattr(theirs, part) if as_theirs else frozenset()))
                      | (getattr(denied, part) - mine - getattr(ground.ruled_out, part)
                         - (getattr(theirs, part) if as_theirs or part == "abilities" else frozenset())))

    report = kind == "report"
    if prices := loose("money", report, ground.typed.numbers):
        wrong.append(f"the price {', '.join(prices)} isn't from the owner: write [fill in: the price]")
    asks_when = report or (kind == "question" and bool(_FIRM.search(text)))
    times = [" ".join(x) for x in loose("measures", asks_when)] + loose("when", asks_when)
    if times:
        wrong.append(f"{', '.join(times)} isn't from the owner: write [fill in: the time or size], or say that they asked for it")
    numbers = set(loose("numbers", kind != "claim")) - set(prices) - {t.split()[0] for t in times}
    if numbers:
        wrong.append(f"the number {', '.join(sorted(numbers))} isn't from the owner: leave it out, or say that they asked for it")
    # A question may name what they could need ("do you need it anodized?")
    if kind != "question" and (can := loose("abilities", report)):
        wrong.append(f"the owner didn't say that the shop does or has this: {', '.join(can)}")
    if praise := [p for p in dict.fromkeys(PRAISE.findall(says)) if not own.known.has(p)]:
        wrong.append(f"no praise of the shop, and no offers: {', '.join(praise)}")
    # With "can you" and "whether we can" out of the way
    asked = _ASKS.sub(" ", _OPEN.sub(" ", _NO_PART.sub(" ", plain)))
    if not ground.yes and not left_open and (
            _NO_TROUBLE.search(text) or (AGREES.search(_LIGHT.sub(" ", asked)) and THEIR_JOB.search(asked))):
        wrong.append("the owner didn't say yes to the job: write [fill in: whether you can do it]")
    if not ground.no and DECLINES.search(_OPEN.sub(" ", denies)):
        wrong.append("the owner didn't say no to the job: write [fill in: whether you can do it]")
    if names := list(dict.fromkeys(_names(text, ground))):
        wrong.append(f"these names are in nothing you got: {', '.join(names)}")
    if not wrong and not left_open and kind != "question" and (unknown := _untold(says, denies, kind, ground)):
        wrong.append(f"it isn't clear that the owner said this, so leave it out or use the owner's words: {', '.join(unknown)}")
    return wrong


def _untold(says: str, denies: str, kind: Kind, ground: Ground) -> list[str]:
    """The words that are neither plain nor anyone's who may say them here."""
    topic = kind == "report" or ground.yes or not _CAN.search(_LIGHT.sub(" ", says))
    known = _PLAIN | (frozenset() if _FOR_THEM.search(says) else _ON_THE_SHOP) | ground.own.words | (_YES_PLAIN if ground.yes else frozenset()) | (ground.theirs.words if topic else frozenset())
    heard = known | ground.theirs.words | ground.ruled_out.words | _YES_PLAIN
    found = [w for text, fine in ((says, known), (denies, heard)) for w in _WORD.findall(WHEN.sub(" ", digits(REPORT.sub(" ", text))))
             if not all(_stem(part) in fine for part in w.split("-") if part)
             and w not in PLAIN_CAPITALS | ground.name]
    return list(dict.fromkeys(w.lower() for w in found))


# ── Sentences ─────────────────────────────────────────────────────

# A sentence with the space after it. Not after a short word with a dot, such as "No." or "approx."
_SENTENCE = re.compile(r"[^\n]*?[.!?][\"')\]]*(?=\s|$)|[^\n]+")
_SHORT = re.compile(r"\b(?:no|approx|dr|mr|mrs|ms|st|inc|co|e\.g|i\.e|vs|qty|dia)\.$", re.IGNORECASE)


def sentences(text: str) -> list[str]:
    """The text in pieces that give it back when they are joined. Line breaks are pieces too."""
    pieces: list[str] = []
    for line in re.split(r"(\n+)", text):
        if not line or line.startswith("\n"):
            pieces += [line] if line else []
            continue
        whole = ""
        for part in _SENTENCE.findall(line):
            whole += part
            # A dot inside a mark ends no sentence
            if not _SHORT.search(whole) and whole.count("[") == whole.count("]"):
                pieces.append(whole)
                whole = ""
        pieces += [whole] if whole else []
    return pieces
