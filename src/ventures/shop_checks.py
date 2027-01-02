"""Whether a sentence of the CRO role's draft rests on something Hunter said (shop_words.py asks).

Two texts speak for the shop: the facts he wrote down, and what he typed for this message. A message he
approved before counts too, but for what it only repeated of the other side's words. What they wrote says
only what they want. What he rules out ("no titanium", "don't take the job") backs nothing.

The rule is to mark whatever can't be told. A sentence is one of three kinds:

- a report repeats what they said ("you asked for 40 by March 3"). Its figures and words have to be theirs or his
- a question may name what they could need, but no price, time or number from nowhere, and it offers nothing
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
    r"|a (?:day|week|month)|in no time|no time at all|take (?:too |very |that )?long|before long|mondays?|tuesdays?"
    r"|wednesdays?|thursdays?|fridays?|saturdays?|sundays?"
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
    r"\b(?:best|leading|top[- ]rated|number one|award\w*|trusted|loved|proven|guarantee\w*|free|discount\w*|cheap\w*"
    r"|afford\w*"
    r"|competitive\w*|low(?:er|est)? (?:price|cost)s?|fair prices?|money[- ]back|testimonials?|unbeatable|premium|experts?"
    r"|expertise|experienced?|state[- ]of[- ]the[- ]art|world[- ]class|(?:high[- ])?quality|high[- ]precision|fast|quick"
    r"|rush|speciali[sz]\w*|reliab\w*|reputation|(?:our|other|many) (?:customers?|clients?)|everyone|years)\b")

# ── What is ruled out ─────────────────────────────────────────────

# No denial at all: "without trouble", "no problem", "not only"
_IDIOM = _words(r"\b(?:(?:no|not an?|without|isn't an?|won't be an?)(?: any| much| big)? (?:problems?|trouble|issues?"
    r"|doubt|hesitation|delay"
    r"|sweat|worries|fuss)|not (?:only|just|merely)|(?:do|does)n't (?:only|just|merely)|can't wait"
    r"|no later than)\b")
_NO = (r"\b(?:no|not|never|nor|neither|without|except|cannot|unable|don't|doesn't|didn't|can't|won't|wouldn't|couldn't|shouldn't"
    r"|isn't|aren't|ain't|stop|avoid|refuse|decline)\b")
# In his words it reaches far, in a draft's only to the next comma: what can't be told then backs nothing
_HIS_NO = _words(rf"{_NO}(?:(?!\bbut\b|\bonly\b|, ?(?:but|yes|we|i|it|just)|, (?:\$|\d))(?:[^.;\n]|\.(?=\d)))*")
# Nor does a part of his words that says it is over, or not so yet: "titanium is out", "we used to weld"
_NOT_NOW = _words(r"\b(?:(?:is|are|'re|'s) (?:out|off|over|gone|broken|down)|used to|stopped|quit|gave up|no longer"
    r"|beyond us|(?:hope|plan|planning|wish)(?:ing)? to"
    r"|someday|one day|not yet|too (?:big|small|hard|much) for)\b")
_NO_PART = _words(rf"{_NO}(?:(?!\b(?:but|and|only|so|because)\b)(?:[^.,;:\n]|[.,](?=\d)))*")
# "I can't promise March 3" holds nobody to anything
_NO_WORD = _words(r"\b(?:(?:can't|cannot|(?:not able|unable) to)(?: yet)? (?:promise|say|tell|commit|guarantee)"
    r"|not sure|don't know)\b"
    r"(?!.*\b(?:more|less|later|over|than|no|refuse)\b)(?:(?!\b(?:but|and|so)\b)(?:[^.,;:\n]|[.,](?=\d)))*")

# ── Yes and no to the job ─────────────────────────────────────────

_IT = (r"(?:it|them|this|these|those|that|ones?(?!-| (?:question|thing|more|other|last)\b)|your|all|everything|both"
    r"|the (?:parts?|jobs?|pieces?|brackets?|orders?|work|run|batch))")
_DO = (r"(?:do|make|build|machine|mill|turn|handle|produce|manufacture|fabricate|run|hold|meet|deliver|ship|fix|repair|start|begin"
    r"|finish|complete|cut|weld|accept)")
_YES_WORD = r"(?:yes|yep|yeah|sure|absolutely|definitely|certainly|of course|no problem|not a problem|no trouble|no worries)"
_THANKS = r"\b(?:thanks|thank you)(?: \w+)? for"
_ORDERED = r"(?:\w+ ){0,2}(?:orders?|ordering|go[- ]?ahead|business|deposit|payment|confirm\w*|approv\w*|accepting|agreeing|choosing)\b"
AGREES = _words(
    rf"\b(?:we|i)(?:'(?:ll|d|re|m)| \w+){{0,4}}? (?:{_DO}|take on|take {_IT}|get {_IT}|have {_IT}|send {_IT}"
    rf"|do business)\b(?! sure\b)"
    rf"|\b(?:happy|glad|able|ready|pleased|love) to (?:{_DO}|take|have {_IT}|get)\b(?! a (?:look|call))"
    r"|\b(?:can|could|will|'ll|to) help (?:you )?(?:out|with)\b"
    rf"|\bon (?:the|its|their) way\b|\byour (?:orders?|jobs?|parts?|pieces?|brackets?) (?:is|are|goes|go|comes?)\b"
    rf"|\b(?:that|this|your|the same) price (?:is|too)\b"
    rf"|{_THANKS} {_ORDERED}"
    rf"|(?<!\bonce )(?<!\bwhen )(?<!\bif )\byou(?:'ll| will| can| should| would)? (?:have|get|receive|expect|count on"
    rf"|pick up) {_IT}\b"
    rf"|\b{_IT}(?: \w+)?(?:'ll| will| can| would| should)? (?:be |get )?(?:done|made|machined|ready|finished"
    rf"|delivered|shipped|works?|is fine)\b"
    r"|\b(?:\w+day|date|time|price|budget|quantity) (?:works?|is fine|is ok(?:ay)?)\b"
    rf"|\b(?:doable|sounds good|count on us|deal|consider it|take (?:good )?care of|let's|on us|on the house|(?:is"
    rf"|are) ours|why not|have (?:the )?(?:time|room|space|capacity))\b|\b{_YES_WORD}\b")
THEIR_JOB = _words(rf"\b(?:{_IT}|for you|you)\b|\b(?:\w+day|date|time|price|budget|quantity) (?:works?|is)\b"
    rf"|\b(?:doable|sounds good|deal|ours|why not|have|let's|on us|on the house|on \w+ way)\b"
    rf"|{_THANKS}|\b{_YES_WORD}\b")
DECLINES = _words(rf"{_NO}(?: \w+){{0,2}}? (?:{_DO}|take|help)\b.*\b{_IT}\b|{_NO}(?: \w+){{0,2}}? (?:{_DO}|help)\s*\Z")
# What may be sent, had or put without a yes
_INFO = "(?:message|drawing|quot|pric|estimate|answer|detail|info|number|photo|picture|sketch|file|list|email|call|dimension|size|question|note|request)"
# What binds as it stands, whatever light words go before it: "I'll send you the parts", "we have the material", "we do"
_BINDS = _words(r"\b(?:we|i)(?:(?:'ll|'d|'re|'m|'ve)?(?: \w+){0,3}?) (?:send|bring|get|give|drop|hand|put)(?: (?:you"
    r"|them|it))?(?: (?:your|the|all|those|these)(?: (?!" + _INFO + r")\w+)| to you\b)|\b(?:bring|get|drop) (?:it"
    r"|them|these|those) (?:to|over|off|by|back)\b"
    r"|\b(?:give|do|match|meet|honou?r)(?: you)? (?:that|this|your|the same) (?:price|budget|figure"
    r"|number|date)\b"
    r"|\b(?:we|i)(?: have|'ve(?: got)?| got) (?:(?:the|all|enough|every) (?!" + _INFO + r")|what "
    r"|(?:made|done|built) )"
    r"|\b(?:we|i) (?:do|can|will|could|would)\W*\Z|\A\W*(?:on it|will do)\b|\b(?:we|i)(?:'re|'m| are"
    r"| am) (?:on it|in)\W*\Z|\b(?:keep|stick) to (?:your|the|that)\b"
    rf"|\b(?:we|i)(?:'d| would)? (?:like|want|love) (?:{_IT})(?! (?:to|drawing|photo))"
    rf"|\bopen to (?:making|doing|taking|building)\b"
    r"|\byou(?:'ll| will) (?:be (?:happy|glad|pleased|satisfied)|like|love)\b|\byou(?:'ll"
    r"| will) (?:have|get|receive)\b.*\b(?:parts?|pieces?|brackets?|orders?)\b"
    r"|\b(?:where|when) (?:to|(?:should|can|do|may) (?:we|i)) (?:send|ship|deliver|start|bring"
    r"|drop)\b(?! (?:the|my|a|our|your) " + _INFO + r")"
    r"|\A(?!.*\b(?:what|how|where|which|who|when|if|whether)\b).*\bit is\W*\Z")
# "Once I have these details" and "if we get it" promise nothing by themselves
_ONCE = _words(r"\b(?:once|when|if|after|as soon as|until|before) (?:we|i)(?:'ve|'d)?(?: have| had| get| got| receive"
    r"| see| saw| know)?\b")
# Nor does a question of theirs to answer: "would a later date work?"
_WOULD_IT = _words(r"\A\W*(?:is|are|was|would|will|does|do|did|could|can|which|what|when)\b")
_IT_WORKS = _words(r"\b(?:\w+day|date|time|price|budget|quantity)(?: that)? (?:works?|is fine|is ok(?:ay)?)\b")
# And a no that has no "no" in it
_LETS_GO = _words(rf"\b(?:turn(?:ing)? (?:\w+ ){{1,3}}?down|pass(?:ing)? on (?:{_IT}|the job|your))\b")
# A yes that is worded as a no
_NO_TROUBLE = _words(r"\b(?:(?:no|not an?|without|won't be an?)(?: any| much| big)? (?:problems?|trouble|issues?"
    r"|worries|sweat|doubt)|why not|can't wait"
    r"|(?:can't|cannot|won't|wouldn't|couldn't|never) (?:say no|refuse|pass|turn (?:\w+ ){1,3}?down))\b"
    r"(?!(?: at all)? if you (?:went|go|decided?|chose|choose|changed|no longer|don't|can't|found)\b)")
# "If you went with another shop, no problem" lets them go
_LET_GO = _words(r"\bif you (?:went|go|decided?|chose|choose|changed|no longer|don't|can't"
    r"|found)\b[^.;]*?,? (?:that's |that is |it's )?(?:no|not a) (?:problem|trouble|worries)\b(?: at all)?\W*\Z")
_A_PRICE_IS = _words(r"\b(?:the|our|its?|total|this) (?:price|cost|total|estimate) (?:is|are|would be|will be|comes)\b")
_NO_COST = _words(r"\b(?:no|without|zero|not|never|don't|doesn't|won't|isn't)(?: \w+){0,2}? (?:costs?|charg\w+|fees?"
    r"|deposits?|pay\w*)\b")
# His has to name the job or the parts: "I'll start with a quote" and "we can hold 0.005" are no yes
OWN_YES = _words(rf"\b(?:yes|yep|yeah|go ahead|(?:happy|glad|able) to (?:{_DO}|take|help)(?: (?:{_IT}|\d+)|\W*\Z)"
    rf"|(?:we|i)(?: can| could| will|'ll|'d)(?: \w+)? (?:{_DO}|take|take on|have"
    rf"|get)(?: on)? (?:the )?(?:{_IT}|\d+ (?!inch|thou|mm|tenths|hour|day|week)[a-z]+)"
    rf"|(?:accept|take|do|make) (?:{_IT}|the job|the order))\b")
_JUST_OK = _words(r"\A\W*(?:sure|ok(?:ay)?)\W*\Z")
# A part of what he typed that is about the job, and says no or isn't sure
_ABOUT_JOB = _words(rf"\b(?:{_DO}|take|help|jobs?|yes|say|promise|agree|commit|sure|able|{_IT})\b")
_UNSURE = _words(r"\b(?:if|unless|depends?|until|maybe|might|probably|perhaps|unsure|hopefully|(?:have|need"
    r"|want) to (?:check|look|see|think)"
    r"|think about|too busy|pass on|skip|reject|turn (?:\w+ )?down|hold off|stall)\b")
# A part of his words with one of these backs only a sentence that leaves it open as well: "maybe we can weld"
_HEDGE = _words(r"\b(?:maybe|might|probably|perhaps|possibly|unsure|hopefully|not sure|i think|we'll see|(?:have|need|want) to (?:check|look|see|think))\b|\?")
_CONDITION = _words(r"\b(?:if|unless|depend(?:s|ing)?|until|provided|assuming|as long as)\b")
_LEAVES_OPEN = _words(rf"{_CONDITION.pattern}|{_HEDGE.pattern}|\b(?:may|once|when)\b")
# Only where the same part is about the job: "can they send a drawing?" leaves his yes alone
_ALSO_UNSURE = _words(r"\bwait\b|\?")
# What he wants to ask them or find out says nothing of the shop: "ask if we can", "ask for a drawing"
_TO_ASK = _words(r"\b(?:(?:ask|check|see|know|find out|wonder)\w*(?: \w+)? (?:if|whether|what|how|which|when)"
    r"|ask(?: \w+)? (?:to|for|about))\b"
    r"(?:(?!\band (?:say|tell|we|i|it|that)\b)(?:[^.,;\n]|[.,](?=\d)))*")

# ── The kinds of sentence ─────────────────────────────────────────

# "You asked whether we can" promises nothing
_OPEN = _words(r"\b(?:whether|if) (?:we|i|it|they|that|this) (?:can|could|will|would|are|is|have|do)\b")
REPORT = _words(
    r"\b(?:(?:i|we) (?:understand|see|saw|read|got|received|noticed|know|hear|heard)(?: that)? )?you(?:'ve|'re"
    r"|'d)?(?: have| had| are| were)?"
    r" (?:asked|ask|asking|said|say|mentioned|wrote|told|needed|need|wanted|want|requested|looking|would like|like"
    r"|hope|hoping)\b"
    rf"|{_THANKS}\b(?! {_ORDERED})|\b(?:i|we) (?:have |just )?(?:got|received|read|saw|have) your (?:message|note"
    rf"|email|request|drawing|question)\b"
    r"|\b(?:about|regarding|on) your (?:message|note|email|request|question)\b|\b(?:sorry|glad) to hear\b"
    r"|\bfollowing up on\b")
# What speaks for the shop, or says how things will be. With it a sentence is a claim
_SHOP = _words(r"\b(?:we|i|our|ours|my|mine)\b|\byou(?:'ll| will| can (?:have|expect|count|get|pick))\b"
    r"|(?<!\bonce )(?<!\bwhen )(?<!\bif )\byou (?:get|receive|have (?:it|them))\b"
    r"|\b(?:will|'ll)\b|\b(?:ready|done|finished|completed|delivered|shipped|made) (?:by|in|on|within"
    r"|before|for)\b"
    r"|\b(?:prices?|costs?|total|rate) (?:is|are|would|of|comes?)\b|\b(?:that|it|this) (?:is|would be"
    r"|comes to|runs|takes|costs)\b"
    rf"|\b{_YES_WORD}\b")
_AS_ASKED = _words(r"\bas (?:you|we|i|per|agreed|discussed|requested|promised)\b")
# Neither does a question of when to talk, nor "can you"
_ASKS = _words(r"\b(?:can|could|would|will|do|did|are|have) you\b|\b(?:can|could|should|may|shall) (?:we|i) (?:talk"
    r"|call|come|see|visit|meet|ask|stop by|have a)\b|\b(?:which|what) \w+ (?:works?|is fine)\b")
_FIRM = _words(r"\b(?:firm|fixed|deadline|need|flexible|room)\b")
# What makes a claim one about work: then a word of theirs in it is no mere topic
_CAN = _words(rf"\b(?:can|could|will|'ll|able|offer|ready|specialize|works?|ours?|{_DO})\b")
_LIGHT = _words(r"(?:\b(?:can|could|will|would)|'ll|'d)(?: then| also)? (?:give|send|tell|let|call|write|look|talk"
    r"|check|see|need|like|be in touch"
    r"|know|work out|put together|answer|review|go (?:over|through)|follow up|get back"
    r"|be happy to (?:talk|answer|look|help))\b")
# Polite words that bind nobody
_POLITE = _words(
    r"\b(?:feel free to|toll[- ]free|free to)\b|\bquick (?:note|question|call|chat|look)\b|\bbest (?:way|time"
    r"|number) to (?:reach|call)\b"
    r"|\bgood (?:morning|afternoon|evening)\b|\bhope (?:all is|everything is|you've been|you (?:are|have been)"
    r"|you're)(?: \w+)? well\b|\b(?:thanks|thank you) for your (?:patience|time|interest|help)\b"
    r"|\A\W*(?:best(?: regards| wishes)?|all the best|(?:kind|warm) regards|regards|sincerely|cheers|yours(?: truly)?)\W*\Z"
    r"|\benough (?:information|info|details?)\b|\bno longer need\b|\bno (?:hurry|rush)\b(?: on your (?:side"
    r"|end))?(?=\W*\Z)|\b(?:i know )?you(?:'re| are) busy\b|\bkeep (?:this|it) short\b"
    r"|\b(?:sorry|apologies) for (?:the|my) (?:(?:late|slow) reply|delay|wait)\b|\b(?:what|whatever|which|when"
    r"|if that|if this) works(?: best| better)? for you\b|\btalk soon\b|\b(?:good|great|nice) (?:to hear|hearing) from you\b"
    r"|\b(?:pdf|photo|picture|sketch|drawing|file|sample)s? (?:is|are|would be|works?|will do)(?: just)?(?: fine"
    r"| great| good| enough| plenty)?(?=[.!]?\s*\Z| (?:for me|too|to start))"
    r"|\b(?:get back to|be in touch with|hear(?:ing)? from|talk(?:ing)? (?:to|with)) you (?:soon|shortly|again)\b"
    r"|\bgood care\b(?=\s+of yourself)"
    r"|\blook(?:ing)? forward to\b|\bmachine shop\b|\bhave a (?:good|great|nice) (?:day|week|weekend|one)\b"
    r"|\bhope (?:you are|you're|this finds you) well\b")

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
couldn't isn't aren't cannot without except unless appreciate based broken material
thickness width height length diameter weight one ones whether introduce introduction someone else couple usually normally usual went useful break nearby local around neighbor we'd i'd you'd""".split()


# As good as plain where they are asked for something: "please confirm the finish"
_REQUEST = _words(r"\A\W*(?:(?:also|then|if you can|when you can),? )?(?:please|let me know|i(?:'d"
    r"| would)?(?: also)? (?:need|like) to know|it would help to know)\b(?!.*\b(?:we|our|us)\b)")
REQUESTED = """confirm include included finish hole thread radius surface edge corner color count soon fine work right good best well
list mark label measure inside outside center distance angle shape fit""".split()


def _stem(word: str) -> str:
    word = re.sub(r"'(?:s|ll|ve|re|d|m)?\Z", "", word.lower())
    for ending in ("ing", "ed", "es", "s", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[:-len(ending)]
            break
    return word[:-1] if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeioulsz" else word


_WORD = re.compile(r"[A-Za-z][A-Za-z'-]*[A-Za-z]|[A-Za-z]")
_PLAIN = frozenset(_stem(word) for word in PLAIN)
_REQUESTED = frozenset(_stem(word) for word in REQUESTED)
# Plain as well in a sentence on what the shop is, but not in one on what they get
_ON_THE_SHOP = frozenset(_stem(word) for word in "work run offer handle build machine".split())
_FOR_THEM = _words(rf"\b(?:you|your|yours|orders?|whole|price|deal|{_IT})\b")
# What goes with his yes
_YES_PLAIN = frozenset(_stem(word) for word in "yes yep sure absolutely definitely certainly course good great fine sound ready done finish"
                       " complete deal problem trouble care works begin able start build run handle".split())


# And with his no
_NO_PLAIN = frozenset(_stem(word) for word in "busy right moment able fit bigger larger different better suited".split())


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

    def __or__(self, other: "Said") -> "Said":
        return replace(self, **{part: getattr(self, part) | getattr(other, part)
                                for part in ("numbers", "money", "measures", "when", "abilities", "words")})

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


def _hedged(sentence: str) -> tuple[str, str]:
    """A sentence of his in what he says and what he leaves open. A condition reaches to the part before its
    comma, and over all of the sentence when it opens it."""
    if _CONDITION.match(sentence.lstrip(" -*•")):
        return "", sentence
    says, open_, parts = [], [], re.split(r"(?<=, )", sentence)
    for n, part in enumerate(parts):
        condition = n + 1 < len(parts) and _CONDITION.match(parts[n + 1])
        (open_ if condition or _HEDGE.search(part) or _CONDITION.search(part) else says).append(part)
    return "".join(says), "".join(open_)


def _without_no(text: str) -> tuple[str, str, str]:
    """What he says, what he leaves open and what he rules out. What he only wants to ask is none of them."""
    says, leaves_open, rules_out = [], [], []
    for sentence in re.split(r"(?<=[;\n])|(?<=[.!?] )", _TO_ASK.sub(" ", _IDIOM.sub(" ", text.replace("’", "'")))):
        said, open_ = _hedged(sentence)
        leaves_open.append(open_)
        for part in re.split(r"(?<=, )", said):
            (rules_out if _NOT_NOW.search(part) else says).append(part)
    kept, maybe = "".join(says), "\n".join(leaves_open)
    return _HIS_NO.sub(" ", kept), _HIS_NO.sub(" ", maybe), "\n".join([*rules_out, *_HIS_NO.findall(kept)])


def kind_of(text: str) -> Kind:
    """Of a sentence without marks. Whatever isn't plainly one of the others is a claim."""
    if re.search(r":\s*\$\s?\d", text):
        return "claim"  # "you asked for a price: $900"
    bare = _ASKS.sub(" ", _POLITE.sub(" ", _OPEN.sub(" ", text.replace("’", "'"))))
    if _AS_ASKED.search(bare) or _SHOP.search(REPORT.sub(" ", bare)):
        return "claim"
    if text.rstrip(" \"')").endswith("?"):
        return "question"
    return "report" if REPORT.search(bare) else "claim"


# "40 is fine" and "$40" are told apart by what stands around the number, and by whether the 40 is theirs
_NOT_A_PRICE = _words(rf"\b(?:all|those|these|make|do|of|#) ?(?:{NUMBER.pattern})"
                      rf"|(?:{NUMBER.pattern}) (?!(?:each|apiece|a|an|per|total|for|flat|plus|and|or|if|is|ok|okay|fine|works?|sounds|would|will"
                      r"|with|in|on|to|at|but|when|once|then|all|dollars?|bucks|minimum|max|tops|cash|net)\b)[a-z]")


def _prices(say: str, theirs: Said) -> frozenset[str]:
    """The numbers he typed that may be a price, with or without a dollar sign."""
    text = digits(say)
    sure = {_n(a or b) for a, b in MONEY.findall(text)}
    rest = _NOT_A_PRICE.sub(" ", MEASURE.sub(" ", WHEN.sub(" ", MONEY.sub(" ", text))))
    return frozenset(sure | ({_n(n) for n in NUMBER.findall(rest)} - (theirs.numbers - theirs.money)))


# A promise of the shop's in so many words: then a figure of theirs in it is his as well, once he approved it
_OUR_WORD = _words(rf"\b(?:we|i)(?:'ll| can| will)?(?: \w+)? {_DO}\b|\bour (?:price|cost|total)\b|\b(?:price|cost"
    rf"|total) (?:is|would be|comes to)\b")


def _his(sentence: str, theirs: Said) -> bool:
    """Whether a sentence he approved before speaks for the shop, rather than repeat what they said."""
    if kind_of(sentence) != "claim":
        return False
    said = Said.of(sentence)
    shared = any(getattr(said, part) & getattr(theirs, part) for part in ("numbers", "when", "abilities"))
    return not shared or bool(_OUR_WORD.search(sentence))


def _says_yes(text: str) -> bool:
    """Whether a sentence takes the job. text: without what it denies."""
    asked = _ONCE.sub(" ", _ASKS.sub(" ", _OPEN.sub(" ", text)))
    if _BINDS.search(asked):
        return True
    if _WOULD_IT.search(text) and text.rstrip().endswith("?"):
        asked = _IT_WORKS.sub(" ", asked)
    return bool(AGREES.search(_LIGHT.sub(" ", asked)) and THEIR_JOB.search(asked))


# An offer in the form of a question: "how does next week sound?", "would you like us to start?"
_OFFERS = _words(r"\b(?:sounds?|by us|(?:us|me) to (?!know|see|look|call|visit|come)|includ\w+|(?:good|ok(?:ay)?"
    r"|deal)\s*\?|like to pay|same price)")
# A question of what they need may name what nobody has named
_RULED_OUT_NEED = _words(r"\b(?:do|does) (?:you|they|it|this|these|the \w+) (?:\w+ )?(?:need|want)\b|\bneeded\b")
_NEED = _words(r"\b(?:do|does|did|would|will|are|is|should) (?:you|they|it|this|these|the)\b|\b(?:which|what|how|needs?)\b")


@dataclass(frozen=True)
class Ground:
    """What a draft may rest on."""
    own: Said       # what the shop's facts and Hunter say, without what they rule out or leave open
    maybe: Said     # what they leave open: it backs only a sentence that does so too
    ruled_out: Said
    to_ask: Said    # what he wants to ask them: good for a question, and for nothing else
    typed: frozenset[str]  # the numbers he typed for this message that may be a price
    theirs: Said    # the other side's words, and who they are
    name: frozenset[str]  # the words of the shop's name and theirs, as they stand. "Works" in one says nothing of work
    yes: bool       # Hunter said that the shop takes the job
    no: bool        # he said that it doesn't

    @classmethod
    def of(cls, ask: Ask, facts: Facts, earlier: str = "", they_had_written: str = "") -> "Ground":
        """earlier: the message he approved before, in answer to they_had_written."""
        before, repeated = [], [ask.theirs, ask.who, they_had_written]
        for piece in sentences(drafts.MARK.sub(" ", earlier).replace("’", "'")):
            # "We might be able to" and "if you send a drawing, we can" were no promise, and don't become one
            sure = not _UNSURE.search(piece)
            (before if sure and _his(piece, Said.of(they_had_written)) else repeated).append(piece)
        own, maybe, ruled_out = _without_no("\n".join([*facts.model_dump(exclude={"name", "signature"}).values(), ask.say, *before]))
        say = _TO_ASK.sub(" ", _IDIOM.sub(" ", ask.say.replace("’", "'")))
        parts = [part for part in re.split(r"[.,;\n]|\bbut\b", say) if part.strip()]
        no = any(re.search(_NO, part, re.IGNORECASE) and _ABOUT_JOB.search(part) for part in parts)
        unsure = bool(_UNSURE.search(say)) or any(_ALSO_UNSURE.search(part) and _ABOUT_JOB.search(part) for part in parts)
        said_yes = bool(OWN_YES.search(digits(say)) or _JUST_OK.match(ask.say)) or any(_says_yes(_NO_PART.sub(" ", _IDIOM.sub(" ", p))) for p in before)
        mine = Said.of(own)
        mine = replace(mine, known=Known.of(f"{mine.known.text}\n{maybe}\n{facts.name}\n{facts.signature}"))
        to_ask = [m[0] for m in _TO_ASK.finditer(ask.say.replace("’", "'"))] + [s for s in sentences(ask.say) if s.rstrip().endswith("?")]
        return cls(mine, Said.of(maybe), Said.of(ruled_out), Said.of(*to_ask),
                   _prices("\n".join(_without_no(ask.say)[:2]), Said.of(ask.theirs, they_had_written)), Said.of(*repeated),
                   frozenset(_WORD.findall(f"{facts.name} {facts.signature} {ask.who}")),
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


_LEFT_OPEN = _words(r"\W*whether (?:or not )?(?:we|i|it|they|that|this) (?!(?:[^\[]* )?(?:we|i|you)(?:'ll|'re|'d"
    r"|'m)?\b)[^,;:\[]*(?:\b(?:is|depends on)|:) ?\[fill in[^\]]*\]\W*\Z")


def wrong_in(sentence: str, ground: Ground) -> list[str]:
    """What in the sentence rests on nothing Hunter said, in words the model can use to do better."""
    text = drafts.MARK.sub(" ", sentence.replace("’", "'"))
    wrong = []
    if (addresses := _addresses(text, ground)) or (LINK.search(text) and not ADDRESS.search(text)):
        wrong.append("write no web or email address that the owner didn't give" + (f": {', '.join(addresses)}" if addresses else ""))
    text = LINK.sub(" ", ADDRESS.sub(" ", text))  # what is in one is no number or name of its own
    text = _POLITE.sub(" then ", text)  # a plain word, so that "I will get back to you" doesn't end as "I will"
    if _LEAVES_OPEN.search(text):
        ground = replace(ground, own=ground.own | ground.maybe)
    kind, own, theirs = kind_of(text), ground.own, ground.theirs
    # "Whether we can do it by March 3 is [fill in: ...]": left open, as it should be
    if left_open := bool(_LEFT_OPEN.match(sentence.replace("’", "'"))):
        kind = "report"
    plain = _NO_WORD.sub(" ", _IDIOM.sub(" ", text))
    lets_go = bool(_LETS_GO.search(plain))
    plain = _LETS_GO.sub(" ", plain)
    says, denies = _NO_PART.sub(" ", plain), " ".join(_NO_PART.findall(plain))
    said, denied = Said.of(says), Said.of(denies)

    def loose(part: str, as_theirs: bool, *more: frozenset) -> list:
        """What nobody backs, in what the sentence says and in what it denies ("no more than $900")."""
        mine = getattr(own, part).union(*more, getattr(ground.to_ask, part) if kind == "question" else ())
        return sorted((getattr(said, part) - mine - (getattr(theirs, part) if as_theirs else frozenset()))
                      | (getattr(denied, part) - mine - getattr(ground.ruled_out, part)
                         - (getattr(theirs, part) if as_theirs or part == "abilities" else frozenset())))

    report = kind == "report"
    if prices := loose("money", report, ground.typed & own.numbers):
        wrong.append(f"the price {', '.join(prices)} isn't from the owner: write [fill in: the price]")
    elif kind == "claim" and _A_PRICE_IS.search(says) and not said.numbers and not drafts.MARK.search(sentence):
        wrong.append("the owner didn't say what it costs: write [fill in: the price]")
    asks_when = report or (kind == "question" and bool(_FIRM.search(text)))
    times = [" ".join(x) for x in loose("measures", asks_when)] + loose("when", asks_when)
    if times:
        wrong.append(f"{', '.join(times)} isn't from the owner: write [fill in: the time or size], or say that they asked for it")
    numbers = set(loose("numbers", kind != "claim")) - set(prices) - {t.split()[0] for t in times}
    if numbers:
        wrong.append(f"the number {', '.join(sorted(numbers))} isn't from the owner: leave it out, or say that they asked for it")
    # A question may name what they could need ("do you need it anodized?")
    if kind != "question" and (can := [a for a in loose("abilities", report) if not (a.startswith("toleranc") and said.numbers and not numbers)]):
        wrong.append(f"the owner didn't say that the shop does or has this: {', '.join(can)}")
    if kind == "question" and (can := [
            a for a in loose("abilities", True)
            if not (_RULED_OUT_NEED if a in ground.ruled_out.abilities else _NEED).search(text)]):
        wrong.append(f"the owner didn't say that the shop does or has this: {', '.join(can)}")
    if _NO_COST.search(text) and not {"cost", "charg", "fee", "deposit", "pay"} & ground.ruled_out.words & _stems(text):
        wrong.append("the owner didn't say that anything is free, or paid later")
    if praise := [p for p in dict.fromkeys(PRAISE.findall(says)) if not (own.known.has(p) and _stems(p) <= own.words)]:
        wrong.append(f"no praise of the shop, and no offers: {', '.join(praise)}")
    # With "can you" and "whether we can" out of the way
    offers = kind == "question" and bool(_OFFERS.search(text))
    if not ground.yes and not left_open and (offers or (_NO_TROUBLE.search(text) and not _LET_GO.search(text)) or _says_yes(says)):
        wrong.append("the owner didn't say yes to the job: write [fill in: whether you can do it]")
    wont = denied.abilities and denied.abilities <= ground.ruled_out.abilities  # "we don't weld" isn't about the job
    if not ground.no and not wont and (lets_go or DECLINES.search(_OPEN.sub(" ", denies))):
        wrong.append("the owner didn't say no to the job: write [fill in: whether you can do it]")
    if names := list(dict.fromkeys(_names(text, ground))):
        wrong.append(f"these names are in nothing you got: {', '.join(names)}")
    if not wrong and not left_open and kind != "question" and (unknown := _untold(says, denies, kind, ground)):
        wrong.append(f"it isn't clear that the owner said this, so leave it out or use the owner's words: {', '.join(unknown)}")
    return wrong


def _untold(says: str, denies: str, kind: Kind, ground: Ground) -> list[str]:
    """The words that are neither plain nor anyone's who may say them here."""
    size = frozenset({_stem("tolerance")}) if ground.own.measures else frozenset()  # any figure for it is checked
    asked = _REQUESTED if _REQUEST.search(says) else frozenset()
    topic = kind == "report" or ground.yes or not _CAN.search(_LIGHT.sub(" ", says))
    nothing = frozenset()
    known = (_PLAIN | asked | size | ground.own.words | (nothing if _FOR_THEM.search(says) else _ON_THE_SHOP)
             | (_YES_PLAIN if ground.yes else _NO_PLAIN if ground.no else nothing) | (ground.theirs.words if topic else nothing))
    heard = known | ground.theirs.words | ground.ruled_out.words | _YES_PLAIN | (_NO_PLAIN if ground.no else frozenset())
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
