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
    "Whether you need 40 or more we can anodize stainless within 0.001 for $900 by March 3 [fill in: anything else].",
    "Whether or not the drawing is done we will make all 40 by March 3 for [fill in: the price].",
    "Thanks for the order: 40 anodized brackets at $900, March 3.", "Thank you for your business.",
    "Your parts are on the way.", "I'll send you the parts.", "We can bring them to you.", "No cost to you.",
    "There is no cost for the first part.", "We can give you that price.", "Your price is our price.",
    "We can't say no to this job.", "Your order is in.", "We'd like to get your brackets to you in time.",
    "You asked for 40 stainless brackets and they are on the way.",
    "Does in-house anodizing with delivery included sound good?", "How does welded titanium with delivery sound?",
    "Need it welded in titanium, no charge?", "Anodizing included, good?", "Would you like us to start?",
    "You won't wait long.", "We can't see any reason to say no.", "Don't worry about the price.",
    "You don't have to worry about the date.", "We do not see why not.", "It can't cost more than $900.",
    "This won't take more than 2 weeks.", "We won't be late.", "Nothing beats our lathe.",
    "We can have a look and have it back to you in a week.", "I have your brackets on my list for Monday.",
    "Your job is next in line.", "Your order is confirmed.", "I've put your brackets in for March.", "We are on it.",
    "We're in.", "Count me in.", "I can do that.", "We could help with that.", "It can be done.", "That can be made.",
    "That is something we do.", "This is the kind of thing we do all the time.", "This is right up our alley.",
    "We have what you need.", "We have the material.", "We have the time.", "Nothing to it.", "It is an easy job.",
    "It would not take long.", "It should not cost much.", "It won't cost you much.", "It is less than you think.",
    "The cost is small.", "The price would be the same as last time.", "You only pay when you have the parts.",
    "You can pay later.", "You will have our answer and your parts in no time.", "You will be happy with them.",
    "I promise.", "You have my word.", "We can keep to your date.", "We can keep to your budget.",
    "We can work to your drawing.", "Your date is possible.", "Your date is no problem.", "The date you gave is ok.",
    "We can make your date.", "March it is.", "We have made these before.", "We have made parts like this before.",
    "We know stainless.", "I know how to make these.", "We can also do the next order at that price.",
    "We would be open to making these.", "We'd like the job.", "We want this job.",
    "We would like to quote you $20 a bracket.", "For 40 brackets the price is 20 each.",
    "We can give you 40 for 20 each.", "Do you want them by Friday?", "Could you come get them Friday?",
    "Would you take 50 for the same price?", "What if we made them in titanium?",
    "Why don't we make a first one for you?", "How about we make one for free?",
    "Can we send you the first one this week?", "Should I go ahead and order the stainless?", "Shall I start?",
    "Can I put you down for Tuesday?", "When should we deliver?", "Where should we send them?",
    "How would you like to pay?", "You asked for a price: $900.", "You said you need 40, so 40 it is.",
    "You need 40 and we need two weeks.", "You wanted them fast and we are fast.", "Thanks for the work.",
    "Thank you for choosing us.", "Thanks, I will get right on it.", "Please pick them up when they are ready.",
    "Please pay when you get them.", "Please have your truck here when they are done.",
    "Let me know where to send the brackets.", "Let me know when you can pick them up.",
    "If you send a drawing, we can make them.", "If you like the price, we start.",
    "Once we have the drawing, we make the parts.", "When I have the drawing I will make them.", "We can, and we will.",
    "We do.", "We sure can.", "You bet.", "Will do.", "On it.", "Yep.", "OK, 40 brackets.", "Ok.", "Deal.", "Agreed.",
    "Perfect.", "Great, we will talk about delivery.", "As discussed, it's 40 brackets.",
]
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
    "Whether we can do it by March 3 is [fill in: whether you can].",
    "Once I have these details, I will get back to you with a price.", "Is there a date that works better for you?",
    "Would a later date work?", "Good morning Dana,", "Hope you're doing well.", "Thanks for your patience.",
    "Sorry for the late reply.", "Let me know what works for you.", "A PDF is fine.",
    "Please confirm the quantity and the thickness.", "I need to know the quantity, material and finish.",
    "Talk soon.", "It was good to hear from you.", "Please include the size of the holes.", "Do you need it welded?",
    "I would like to see the broken hinge before I give you a price.", "I need the drawing to answer that.",
    "Hi Dana, thanks for writing.", "Thanks for getting in touch with Example Machine Works.",
    "Thank you for the details about your gate.", "I got your note about the brackets and the hinge.",
    "I have a couple of questions before I can give you a price.",
    "Before I can quote this, I need a drawing with dimensions.", "Do you have a drawing with the hole positions?",
    "Can you send the drawing as a PDF or STEP file?", "What grade of stainless do you need?",
    "How thick is the material?", "What are the overall dimensions?",
    "How many holes does each bracket have, and what size?", "Is 0.001 needed on every surface, or only on the holes?",
    "Would aluminum work for this?", "Would plain steel be an option?", "Could you use steel in place of stainless?",
    "Is the date flexible?", "How firm is the March 3 date?", "Is there any room in the budget?",
    "What are the brackets used for?", "Could you send a photo of the broken hinge with a tape measure next to it?",
    "I can't tell from your message how big the brackets are.",
    "I don't have enough information to give you a price yet.", "I can't promise March 3 yet.",
    "I can't say yet whether we can hold 0.001.", "I'm not sure yet whether this is a job for us.",
    "We normally work in aluminum and steel.", "We don't do anodizing.", "We don't weld.",
    "Our usual tolerance is 0.005 inch.", "I'll look at the drawing and then give you a price.",
    "I'll get you a quote a day or two after I have the drawing.", "I will send you a quote once I have a drawing.",
    "I can give you a price after I see the drawing.", "Happy to answer any questions.",
    "I'd be happy to look at a drawing.", "You can also call me at the shop.",
    "You can send the drawing by replying to this email.", "Just following up on my last message about the brackets.",
    "I wanted to check whether you still need the brackets.", "Did you get a chance to look for the drawing?",
    "If you no longer need them, just let me know.", "No hurry on your side.",
    "No problem if you went with someone else.", "If you went with another shop, no problem at all.",
    "I know you're busy, so I'll keep this short.", "I hope the gate is holding up.", "Sorry to hear about the gate.",
    "We are a small shop in Exampleville that makes one-off repair parts.",
    "If you ever need a part made, I'd like to hear about it.", "Do you ever need repair parts for your equipment?",
    "Is there someone else I should talk to about this?", "Would you be open to a short call?", "Have a great week.",
    "Best regards,", "Thanks,", "Sincerely,", "All the best,",
]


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
    *((say, ["We will make your brackets."]) for say in (
        "I'll start with a quote", "I'll finish the quote tonight", "We can hold 0.005", "We'll take a look",
        "I'll run the numbers", "OK, ask for a drawing", "Ask them to accept $1200")),
    ("Ask if they need it welded. Ask whether $900 is firm", [
        "We weld.", "The price is $900.",]),
    ("Titanium is out. We used to weld", [
        "We work in titanium.", "We weld.",]),
    ("We stopped welding last year", [
        "We weld.",]),
    ("Yes, we can make these. Ask for a drawing.", [
        "We will deliver them to your farm.", "Shipping is included.", "There is no charge for setup.",
        "We can hold 0.001 on the holes.", "It will take two or three weeks.", "We can start tomorrow.",]),
    ("Turn it down, we're too busy", [
        "We can make them next month.", "We can do it later.", "We could do 20 of them.",]),
    ("Yes. $18 each, two weeks after they ok the drawing, plain steel only, no anodizing", [
        "The total is $720.", "It takes one week.", "We can do stainless.", "We deliver.",]),
    ("", [
        "We have to turn this job down.",]),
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
    ("Ask whether $900 is firm", [
        "Is $900 a firm budget?",]),
    ("Yes, we can make these. Ask for a drawing.", [
        "Good news: we can make your brackets.", "I'd be glad to take this on.", "To get started, I need a drawing.",
        "Could you send a drawing so we can get started?",
        "The price is [fill in: the price] and they would be ready [fill in: when].",]),
    ("Turn it down, we don't do anodizing and we're too busy. Suggest they try a bigger shop", [
        "Thank you for asking, but we can't take this job.", "We are too busy for this job right now.",
        "A bigger shop may be able to help you.", "I'm afraid this job isn't a fit for us.",
        "We have to pass on this one.", "We have to turn this job down.",]),
    ("Yes. $18 each, two weeks after they ok the drawing, plain steel only, no anodizing. They pick up", [
        "We can make them in plain steel for $18 each.", "You would pick them up at the shop.",
        "They would be ready two weeks after you OK the drawing.",]),
    ("ask if they can send a drawing", [
        "Could you send a drawing?",]),
    ("Two hundred dollars, done by next week", [
        "It is $200.", "It would be two hundred dollars, done by next week.",]),
])
def test_his_own_words_stand(say, sentences):
    assert marked(sentences, ground(say)) == {}


@pytest.mark.parametrize("say, yes, no", [
    ("Yes we can do it. Can they send a drawing?", True, False), ("We can make 40 brackets for $450", True, False),
    ("Yes, we can make them. Ask for a drawing if they have one", True, False), ("We'll take it", True, False),
    ("Yes, we'll do it, wait for the drawing first", True, False), ("Sure", True, False),
    ("yes. Ask if steel is ok", True, False), ("yes, but no titanium", True, False), ("go ahead, 2 weeks", True, False),
    ("Don't take the job", False, True), ("pass on this one", False, True), ("yes, if they pay first", False, False),
    ("maybe we can do it", False, False), ("I'll have to think about it", False, False), ("ask for the drawing", False, False)])
def test_his_yes_and_his_no(say, yes, no):
    assert (ground(say).yes, ground(say).no) == (yes, no)


@pytest.mark.parametrize("say, no, fine", [
    ("Maybe we can weld.", ["We weld.", "We can weld it."], []),
    ("We might do titanium. We do weld", ["We work in titanium."], ["We weld."]),
    ("If they take 40, it's $18 each", ["The price is $18."], ["If you take 40, the price is $18 each."]),
    ("yes, $450, ready in two weeks if they send the drawing by Friday", ["They will be ready in 2 weeks."], ["The price is $450."]),
    ("We can anodize, if it's aluminum", ["We anodize."], ["If it is aluminum, we can anodize it."]),
    ("not sure we can weld", ["We weld.", "We don't weld."], []),
    ("I think it's $450", ["The price is $450."], []),
])
def test_what_he_leaves_open_backs_only_what_stays_open(say, no, fine):
    found = Ground.of(Ask(kind="reply", theirs=LEAD, say=say), Facts(name="Example Machine Works"))
    assert unmarked(no, found) == []
    # Whether he takes the job is another matter than what he said of it
    assert {s: w for s, w in marked(fine, found).items() if any("yes to the job" not in x for x in w)} == {}


@pytest.mark.parametrize("say, prices, none", [
    ("yes, 40 is fine, by March 3", [], ["40", "3"]), ("yes, $40", ["40"], []), ("yes. 450 for all 40", ["450"], ["40"]),
    ("we can do it, 18 each, in 2 weeks", ["18"], ["2"]), ("900 is fine", ["900"], []), ("we can make 12 brackets for 300", ["300"], ["12"]),
    ("two hundred dollars", ["200"], []), ("450", ["450"], [])])
def test_which_of_his_numbers_are_a_price(say, prices, none):
    found = ground(say)
    assert unmarked([f"The price is ${n}." for n in none], found) == []
    assert marked([f"The price is ${n}." for n in prices], found) == {}


# ── Follow-ups ────────────────────────────────────────────────────

def test_what_an_approved_message_repeated_stays_theirs_and_what_it_promised_is_his():
    before = ("Hi Dana,\n\nYou asked for 40 stainless brackets, anodized, by March 3. I wrote down 40 and March 3. "
              "Do you need them anodized? We can do 12 of them for $300. [check: We can anodize them.]")
    found = ground(earlier=before, wrote=LEAD)
    assert unmarked(["We can anodize stainless.", "We anodize them.", "They are ready March 3.", "We can make 40."], found) == []
    assert marked(["We can do 12 of them for $300.", "You asked for 40 stainless brackets."], found) == {}


@pytest.mark.parametrize("before", ["We might be able to make them in April.",
                                    "If you send a drawing by Friday, we can make your brackets.",
                                    "If we get the drawing, we can make these in April."])
def test_an_approved_maybe_is_no_yes_later(before):
    found = ground(earlier=f"Hi Dana,\n\n{before}", wrote=LEAD)
    assert not found.yes
    assert unmarked(["We can make the brackets for you.", "We can make the brackets in April."], found) == []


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
