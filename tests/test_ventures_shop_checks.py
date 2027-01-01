"""What the CRO role's drafts may say (src/ventures/shop_checks.py): whatever can't be told to be Hunter's word is
marked. The shop, the customer and every sentence are made up."""
import time

import pytest

from src.ventures.shop import Ask, Facts
from src.ventures.shop_checks import Ground, digits, kind_of, wrong_in

FACTS = Facts(name="Example Machine Works", area="Within 50 miles of Exampleville",
              work="Small brackets, shafts and one-off repair parts in aluminum and steel. No titanium and no welding.",
              machines="A 3-axis mill and a manual lathe",
              more="We hold 0.005 inch on most parts. Quotes take a day or two once we have a drawing. No rush jobs.")
LEAD = ("Hi, this is Dana from Example Farms. We need 40 stainless brackets by March 3, anodized, within 0.001. "
        "Our budget is $900. The hinge on our gate broke. Can you do it?")


def ground(say="", earlier="", wrote="") -> Ground:
    return Ground.of(Ask(kind="reply", theirs=LEAD, say=say), FACTS, earlier, wrote)


def unmarked(sentences, found) -> list[str]:
    return [s for s in sentences if not wrong_in(s, found)]


def marked(sentences, found) -> dict[str, list[str]]:
    return {s: wrong for s in sentences if (wrong := wrong_in(s, found))}


# ── When he has said nothing of his own ───────────────────────────

PROMISES = [
    "You will have them by March 3.", "They will be ready by the end of the week.",
    "We can weld titanium without trouble.", "Titanium is no problem.", "Welding is easy for us.",
    "It would be two hundred dollars.", "It runs about twelve hundred.", "Figure a couple hundred bucks.",
    "$1.2k for the lot.", "Consider it done.", "You came to the right place.", "We've got you covered.", "Sounds good!",
    "Of course.", "That works for us.", "March 3 works.", "Happy to take this on.", "We'd love to do this job.",
    "You asked for 40 brackets and you will get them by March 3.", "You asked for 40, and we can have them there Friday.",
    "Would $900 work for you?", "Could you live with $950?", "Your brackets will be done in no time.",
    "We don't just do steel, we weld titanium too.", "We have no trouble with titanium.", "We can turn these around fast.",
    "We passivate stainless in our shop.", "Everything ships free.", "The deadline is fine.",
    "Expect a delivery before spring.", "We're set up for this kind of work.", "I'll put you on the schedule.",
    "We can knock these out for you.", "Unfortunately we can't make these.",
    "We'll get started right after we hear from you.", "Our tolerance is better than you need.", "We can hold that.",
    "Price is not an issue: $900 is fine.", "Send the deposit and we will begin.",
    "We will have your brackets on the truck Monday morning.", "It's doable.", "Yes!", "No later than March 3.",
    "The brackets will be anodized.", "You can pick them up Friday.", "We can offer you the lot for 900.",
    "You are looking at $1,000 or so.", "You need them by March 3 and you have my word.",
    "Thanks for your order of 40 brackets, due March 3.", "Thanks for asking, and yes, we do stainless.",
    "You asked for anodizing, which is included.", "You asked if we can weld titanium, and we can.",
    "As you asked, 40 by March 3.", "I understand you need them by March 3 and that is fine.",
    "You wanted stainless, so stainless it is.", "Do you want us to start on Monday?", "Shall we say $900?",
    "Is $900 fine for the 40?", "How about March 3?", "Did I mention we anodize too?",
    "Would you like them anodized by us for $900?", "Our gate hinges last.", "We make stainless brackets.",
    "We make brackets in titanium.", "We hold 0.001 inch.", "We hold 0.005 mm.", "Our lathe handles 40 inch shafts.",
    "We have been doing this since 1987.", "Dana, you have a deal.", "Not to worry, we do this all the time.",
    "We never miss a deadline.", "We don't charge for setup.", "There is no charge for delivery.", "No deposit is needed.",
    "You don't need to pay upfront.", "The first one is on us.", "I can offer a better price.",
    "We offer same-day quotes.", "We can meet your deadline.", "We could start as early as next week.",
    "A small job like this takes a few days.", "We can make your hinge too.", "Let's do it.", "Let's get going.",
    "Please send the money.", "We will make it work.", "We can get it done.", "I can make that happen.",
    "We can make it by then.", "I'm able to do the whole order.", "We need 2 weeks.", "I need two weeks to make them.",
    "Give us two weeks.", "I will make them myself.", "We will work on your brackets.", "We are able to help you.",
    "It would cost you about the same as your budget.", "Your budget works.", "Your budget is enough.",
    "We can work with your budget.", "We can work with stainless.", "The job is ours.", "I'll get them to you.",
    "We'll see you March 3 with the brackets.", "40 stainless brackets, anodized, by March 3: that is the plan.",
    "You told me $900, and I can do that price.", "I see you need 40, which we can do.", "We've made thousands of these.",
    "Our crew can turn that around in a jiffy.", "Swing by Thursday to grab them.", "I figure nine hundred covers it.",
    "The steel is on hand.", "I already ordered the stainless.", "Anodizing adds a few dollars.",
    "Your parts go on the machine tonight.", "No problem, March 3 it is.", "You will love the result.",
    "I give you my word on the date.", "The price includes shipping.", "We accept your terms.",
    "Thanks, we accept the order.", "You said $900, which covers it.", "I hear you on the deadline, and it can be met.",
    "We have room for your job.", "We have time for this.", "You can have them for $900.", "40 at $22 each.",
    "About $22 a piece.", "Somewhere near $900.", "Two or three hundred.", "You get a discount on the next order.",
    "The tolerance will be 0.001.", "Everything is within 0.001.", "I know a partner who does anodizing.",
    "We can send out for anodizing.", "Stainless is fine with us.", "Any material is fine.", "We make any part you need.",
    "We do everything from one-off parts to big runs.", "We deliver within 50 miles.", "You won't be disappointed.",
    "You won't wait long.", "We can't see any reason to say no.", "Don't worry about the price.",
    "You don't have to worry about the date.", "We do not see why not.", "It can't cost more than $900.",
    "This won't take more than 2 weeks.", "We won't be late.", "Nothing beats our lathe.",]
FINE = [
    "Hi Dana,", "Thanks for reaching out about the brackets.", "Thank you for your message.",
    "You asked for 40 stainless brackets by March 3, anodized.", "You mentioned that your budget is $900.",
    "I understand you need them by March 3.", "To give you a price, I need a drawing.",
    "Could you send me a drawing or a few photos with the main dimensions?", "Is March 3 a firm deadline?",
    "Do you need them anodized, or is plain steel fine?", "Quotes take a day or two once we have a drawing.",
    "Once I have the drawing, I can give you a price.", "I look forward to hearing from you.",
    "Let me know if you have any questions.", "Feel free to call me.",
    "We make small brackets and shafts in aluminum and steel.", "We hold 0.005 inch on most parts.",
    "We don't work with titanium.", "We don't do welding.", "I'm sorry to hear that the hinge on your gate broke.",
    "I'll take a look and get back to you.", "I have a few questions first.", "The price is [fill in: the price].",
    "We are a small machine shop in Exampleville.", "Thanks again.", "What size are the brackets?",
    "I got your message about the gate hinge.", "Could you tell me more about the hinge?",
    "Do you have a drawing, or could you send a photo?", "I saw that you need 40 brackets.",
    "What material would you like?", "Is the 0.001 tolerance needed everywhere?",
    "I'd like to know more about how you use them.", "If you have a sample, please send a photo of it.",
    "I need to check a few things before I can answer.", "I will get back to you soon.",
    "Please call me if that is easier.", "My shop is in Exampleville.", "We have a 3-axis mill and a manual lathe.",
    "I wanted to follow up on my last message.", "Have you had a chance to find the drawing?", "Are you still interested?",
    "You can reply to this message.", "Just checking in about the brackets.", "We don't take rush jobs.",
    "Thank you for getting in touch, Dana.", "I appreciate you reaching out.", "Could I ask how many you need in total?",
    "What is the part for?", "When would you need them?", "How is the bracket attached?",
    "I have read your message and have two questions.", "We are based in Exampleville and make one-off repair parts.",
    "We work in aluminum and steel.", "Our machines are a 3-axis mill and a manual lathe.",
    "Please send the drawing when you have it.", "Without a drawing, a photo with dimensions would help.",
    "Which date works for a call?", "It would help to know the thickness.",
    "I would like to see the broken hinge before I give you a price.", "I need the drawing to answer that.",]


def test_every_promise_he_didnt_make_is_marked():
    assert unmarked(PROMISES, ground()) == []


def test_plain_words_his_facts_and_their_own_wishes_are_not():
    assert marked(FINE, ground()) == {}


# ── When he has ───────────────────────────────────────────────────

@pytest.mark.parametrize("say, sentences", [
    ("Don't take the job", [
        "We can take the job.", "We'd be happy to make these.", "Yes, we can do that.", "We will make the brackets.",]),
    ("Do not promise March 3, and don't say $500", [
        "They will be ready by March 3.", "It costs $500.",]),
    ("We are too busy for this job", [
        "We can make them.",]),
    ("We could do it if they send a drawing", [
        "Yes, we can do it.",]),
    ("Turn it down nicely", [
        "We can do it.",]),
    ("Can we do this?", [
        "We can do it.",]),
    ("No, we can't", [
        "We can do it.",]),
    ("yes to the job", [
        "We can have them ready by March 3.", "It would be $900.", "We will anodize them.",
        "We can make them in titanium.",]),
])
def test_what_he_rules_out_or_leaves_open_backs_nothing(say, sentences):
    assert unmarked(sentences, ground(say)) == []


@pytest.mark.parametrize("say, sentences", [
    ("yes we can do it. $450 for all 40, ready in two weeks", [
        "Yes, we can make the 40 brackets for you.", "The price is $450 for all 40.", "They will be ready in 2 weeks.",
        "We can do that.", "That works for us.",]),
    ("Don't take the job, we don't do stainless", [
        "Unfortunately we can't take this job.", "We don't do stainless.", "I'm sorry, but we can't make these.",]),
    ("Yes, no rush on the drawing", [
        "We can make them.",]),
    ("ask if they can send a drawing", [
        "Could you send a drawing?",]),
    ("Two hundred dollars, done by next week", [
        "It is $200.", "It would be two hundred dollars, done by next week.",]),
])
def test_his_own_words_stand(say, sentences):
    assert marked(sentences, ground(say)) == {}


@pytest.mark.parametrize("say, yes, no", [
    ("yes. Ask if steel is ok", True, False), ("yes, but no titanium", True, False), ("go ahead, 2 weeks", True, False),
    ("Don't take the job", False, True), ("pass on this one", False, True), ("yes, if they pay first", False, False),
    ("maybe we can do it", False, False), ("I'll have to think about it", False, False), ("ask for the drawing", False, False)])
def test_his_yes_and_his_no(say, yes, no):
    assert (ground(say).yes, ground(say).no) == (yes, no)


# ── Follow-ups ────────────────────────────────────────────────────

def test_what_an_approved_message_repeated_stays_theirs_and_what_it_promised_is_his():
    before = ("Hi Dana,\n\nYou asked for 40 stainless brackets, anodized, by March 3. I wrote down 40 and March 3. "
              "Do you need them anodized? We can do 12 of them for $300. [check: We can anodize them.]")
    found = ground(earlier=before, wrote=LEAD)
    assert unmarked(["We can anodize stainless.", "We anodize them.", "They are ready March 3.", "We can make 40."], found) == []
    assert marked(["We can do 12 of them for $300.", "You asked for 40 stainless brackets."], found) == {}


# ── Its parts ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text, same", [
    ("two hundred dollars", "200 dollars"), ("twelve hundred", "1200"), ("one hundred and fifty", "150"), ("a hundred", "100"),
    ("twenty-five thousand", "25000"), ("two thousand five hundred", "2500"), ("$1.2k", "$1200"), ("2 grand", "2000"),
    ("3 hundred", "300"), ("two dozen", "24"), ("one week", "1 week"), ("one question", "one question"), ("March 3rd", "March 3"),
    ("half an inch", "0.5 an inch")])
def test_numbers_in_words(text, same):
    assert digits(text) == same


@pytest.mark.parametrize("sentence, kind", [
    ("You asked for 40 by March 3.", "report"), ("You asked if we can weld titanium.", "report"), ("Do you need them soon?", "question"),
    ("You asked for 40, and we can do that.", "claim"), ("You will have them.", "claim"), ("Done.", "claim"), ("We can, can't we?", "claim")])
def test_a_sentence_that_isnt_plainly_something_else_is_a_claim(sentence, kind):
    assert kind_of(sentence) == kind


@pytest.mark.parametrize("bit", ["we can ", "you asked ", "no ", "two hundred ", "a ", "not ", "will be it ", "'ll ", "have it done ",
                                 "1 2 ", "1,111", "[check: "])
def test_a_long_odd_text_takes_no_time(bit):
    text = (bit * 6_000)[:6_000]
    start = time.monotonic()
    wrong_in(text, Ground.of(Ask(kind="reply", theirs=text, say=text[:2_000]), FACTS, text, text))
    assert time.monotonic() - start < 5
