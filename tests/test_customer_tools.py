"""Task 10.1 pure tests: reference parsing, tap ids, customer notes (order, language, no
repetition) and the grounding of customer payloads. No database, no model."""

import string
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app import (
    ai_tools,
    cards,
    customer_reply,
    customer_tools,
    grounding,
    references,
    whatsapp,
)
from app.turn_engine import (
    TEMPLATES,
    TEMPLATES_EN,
    Outcome,
    TurnEngine,
    ground_customer,
    render_customer,
)


def test_a_previously_resolved_listing_without_a_public_row_is_unavailable(monkeypatch):
    monkeypatch.setattr(cards, "load_listings", lambda *args: [])
    binding = customer_tools.CustomerBinding(
        None, SimpleNamespace(agency_id="demo", messages=()), None, None, (),
        language="roman_urdu")
    result = binding.details_card(references.Item(1, "id", "DH6-109"))
    assert result.payloads[0]["interactive"]["body"]["text"] == "DH6-109 abhi available nahi."
    assert result.payloads[0]["interactive"]["action"]["buttons"][0]["reply"]["id"] == "similar:DH6-109"
    assert len(result.payloads) == 1
    assert "header" not in result.payloads[0]["interactive"]  # no old card/photo/price


@pytest.mark.parametrize(("text", "position"), [
    ("Property 2 ki aur pictures", 2), ("#3 ki photos", 3), ("2nd wala ghar", 2),
    ("doosri property", 2), ("teesri wali", 3), ("option 1", 1), ("2 number wali", 2),
    ("aur pictures bhejo", None), ("500 gaz ka ghar 5 lakh", None), ("Phase 8 mein bhi", None),
    ("doosra ghar dikhao", None), ("pehle se sasta", None), ("#1 aur #2", None),
])
def test_text_position(text, position):
    assert references.text_position(text) == position


@pytest.mark.parametrize("reply_id", [
    "photos:DH6-101", "visit:DH6-101", "similar:DH6-101", "listing:DH6-101",
    "clarify:location:0", "clarify:location:none", "clarify:purpose:sale",
    "clarify:purpose:rent", "nomatch:nearby", "nomatch:budget", "handoff:request",
    "handoff:visit:DH6-101", "handoff:agent:all", customer_tools.SHOW_ALL,
])
def test_known_customer_taps(reply_id):
    assert customer_tools.TAP.fullmatch(reply_id)


@pytest.mark.parametrize("reply_id", [
    "photos:dh6-101", "clarify:location:x", "nomatch:cheaper", "handoff:now", "demo_btn_1", "",
    "handoff:visit:dh6-101", "handoff:price:all", "handoff:visit:",
])
def test_other_ids_are_no_customer_taps(reply_id):
    assert not customer_tools.TAP.fullmatch(reply_id)


def test_every_english_template_has_a_roman_urdu_one_with_the_same_fields():
    fields = string.Formatter()
    for key, english in TEMPLATES_EN.items():
        assert key in TEMPLATES
        assert ({f for _, f, _, _ in fields.parse(english) if f}
                == {f for _, f, _, _ in fields.parse(TEMPLATES[key]) if f}), key


def customer(language="roman_urdu", **flags):
    return SimpleNamespace(language=language, gazetteer=None, facts=grounding.Facts(),
                           asked=flags.get("asked", False), results=flags.get("results", False),
                           echoed=flags.get("echoed", False))


CARD = whatsapp.reply_buttons("Ji, ye options hain:", [("photos:DH6-101", "Aur photos")])


@pytest.mark.parametrize("kind", ["failed", "refused", "done"])
def test_an_opened_handoff_is_the_whole_reply_whatever_the_outcome(kind):
    # Audit MA-002: the handoff is committed before a later round fails or refuses; its
    # message is the only one the gate lets through.
    message = whatsapp.cta_url("connecting you", "Chat with Ahmed", "https://wa.me/1")
    binding = SimpleNamespace(**{**vars(customer()), "handoff": message})
    assert render_customer(Outcome(kind, "x", ("requirements_saved",)), binding) == [message]


@pytest.mark.parametrize(("kind", "key"), [("failed", "failure"), ("refused", "refusal")])
def test_without_a_handoff_failure_and_refusal_keep_their_templates(kind, key):
    binding = SimpleNamespace(**{**vars(customer()), "handoff": None})
    assert render_customer(Outcome(kind, "x"), binding) == [whatsapp.text(TEMPLATES[key])]


def test_the_voice_echo_question_is_not_preceded_by_notes_it_already_says():
    # Task 10.2: the echo lists the purpose, budget and the saved values.
    echo = whatsapp.reply_buttons("Aap ne kaha: (no facts in this fake) -- sahi hai?",
                                  [("echo:yes:3", "Haan"), ("echo:edit", "Badlein")])
    notices = ("requirements_saved", "budget_implausible",
               ai_tools.Notice("purpose_inferred", (("purpose", "khareedna"),)))
    out = render_customer(Outcome("done", "stop", notices, payloads=(echo,)),
                          customer(asked=True, echoed=True))
    assert out == [echo]


def test_not_understood_is_said_only_when_the_turn_says_nothing_else():
    # Production turn 4b1d4b0f: three update calls gave "noted", a budget note and "not
    # understood" in one message. The fallback stays only when it is the whole reply.
    unclear = ai_tools.Notice("requirements_unclear")
    out = render_customer(Outcome("done", "iteration_limit",
                                  ("requirements_saved", unclear)), customer())
    assert out == [whatsapp.text(TEMPLATES["requirements_saved"])]
    out = render_customer(Outcome("done", "stop", (unclear,), payloads=(CARD,)),
                          customer(results=True))
    assert out == [CARD]
    alone = render_customer(Outcome("done", "stop", (unclear,)), customer())
    assert alone == [whatsapp.text(TEMPLATES["requirements_unclear"])]


def test_of_several_questions_only_the_first_in_priority_is_sent():
    # Task 10.2: one question per turn; the others stay open in the patch log.
    operator = ai_tools.Notice("budget_operator_ask", (("amount", "8 crore"),))
    place = ai_tools.Notice("location_ambiguous", (("options", "A ya B"),))
    out = render_customer(Outcome("done", "stop", ("requirements_saved", operator,
                                                   "type_unclear")), customer())
    assert out == [whatsapp.text(TEMPLATES["requirements_saved"] + "\n\n"
                                 + TEMPLATES["type_unclear"])]
    out = render_customer(Outcome("done", "stop", ("budget_unclear", place)), customer())
    assert out == [whatsapp.text(TEMPLATES["location_ambiguous"].format(options="A ya B"))]
    one = render_customer(Outcome("done", "stop", ("budget_unclear",)), customer())
    assert one == [whatsapp.text(TEMPLATES["budget_unclear"])]


def test_a_question_with_buttons_replaces_every_text_question():
    question = whatsapp.reply_buttons("Aap ka matlab kaunsi jagah hai?",
                                      [("clarify:location:0", "DHA Phase 6")])
    out = render_customer(Outcome("done", "stop", ("budget_unclear", "type_unclear"),
                                  payloads=(question,)), customer(asked=True))
    assert out == [question]


def test_echo_tap_ids_are_customer_taps():
    for reply_id in ("echo:yes:12", "echo:edit"):
        assert customer_tools.TAP.fullmatch(reply_id)
    assert customer_tools.ECHO_TAP.fullmatch("echo:yes:12").group(1) == "12"
    assert not customer_tools.TAP.fullmatch("echo:yes:")
    assert not customer_tools.TAP.fullmatch("echo:no")


def test_notes_come_before_the_listings():
    notice = ai_tools.Notice("purpose_inferred", (("purpose", "khareedna"),))
    out = render_customer(Outcome("done", "stop", (notice,), payloads=(CARD,)),
                          SimpleNamespace(**{**vars(customer(results=True)),
                                             "facts": grounding.Facts(codes=frozenset(
                                                 {"DH6-101"}))}))
    assert out[0] == whatsapp.text(TEMPLATES["purpose_inferred"].format(purpose="khareedna"))
    assert out[1] == CARD


def test_notes_follow_the_customers_language():
    notice = ai_tools.Notice("purpose_inferred", (("purpose", "kiraye par lena"),))
    [note] = render_customer(Outcome("done", "stop", (notice,)), customer("english"))
    assert note == whatsapp.text(TEMPLATES_EN["purpose_inferred"].format(purpose="to rent"))


def test_a_question_asked_with_buttons_is_not_repeated_as_text():
    question = whatsapp.reply_buttons("Aap ka matlab kaunsi jagah hai?",
                                      [("clarify:location:0", "DHA Phase 6")])
    notices = ("requirements_saved", ai_tools.Notice("location_ambiguous",
                                                     (("options", "A ya B"),)))
    out = render_customer(Outcome("done", "stop", notices, payloads=(question,)),
                          customer(asked=True))
    assert out == [whatsapp.text(TEMPLATES["requirements_saved"]), question]


def test_what_the_results_line_says_is_not_acknowledged_again():
    out = render_customer(Outcome("done", "stop", ("requirements_saved",), payloads=(CARD,)),
                          SimpleNamespace(**{**vars(customer(results=True)),
                                             "facts": grounding.Facts(codes=frozenset(
                                                 {"DH6-101"}))}))
    assert out == [CARD]


def test_an_unsupported_fact_is_replaced_by_agent_confirm_and_nothing_counts_as_shown():
    card = whatsapp.reply_buttons("#1 DH6-101 · PKR 3 crore", [("photos:DH6-101", "Photos")])
    shown = customer_reply.shown_entry("run", [(1, "pid", "DH6-101")])
    out = ground_customer([card, shown], grounding.Facts(codes=frozenset({"DH6-101"})), None,
                          "english")
    assert out == [whatsapp.reply_buttons(
        "I don't have that information — the agent will confirm it.",
        [("handoff:request", "Talk to agent")])]


def test_a_photo_caption_is_checked_too():
    entry = customer_reply.image_entry("pid", "mid", "#2 · DH6-102")
    facts = grounding.Facts(codes=frozenset({"DH6-102"}), positions=frozenset({2}),
                            position_codes={2: "DH6-102"})
    assert ground_customer([entry], facts, None, "english") == [entry]
    assert ground_customer([entry], grounding.Facts(), None, "english") != [entry]


def test_a_reply_of_photos_alone_gets_no_fallback_text():
    # Live 2026-10-18: "Property 1 ki aur pictures" sent "Shukriya! Property dhoondne ..." first.
    entry = customer_reply.image_entry("pid", "mid", "#1 · DH6-101")
    shown = customer()
    shown.facts = grounding.Facts(codes=frozenset({"DH6-101"}), positions=frozenset({1}),
                                  position_codes={1: "DH6-101"})
    assert render_customer(Outcome("done", "stop", payloads=(entry,)), shown) == [entry]
    nothing = render_customer(Outcome("done", "stop"), customer())
    assert nothing == [whatsapp.text(TEMPLATES["customer_default"])]   # no answer: still told


def test_the_same_question_twice_in_one_reply_is_sent_once():
    # Live 2026-10-18: "Kaunsi property ke liye visit?" arrived twice for one message.
    question = whatsapp.list_message("Kaunsi property ke liye visit?", "Chunein",
                                     [(None, [("handoff:visit:all", "Sab", None)])])
    out = render_customer(Outcome("done", "tap", payloads=(question, question, CARD)),
                          customer(asked=True))
    assert out == [question, CARD]


@pytest.mark.parametrize(("language", "size", "expected"), [
    (cards.ENGLISH, 0, ["handoff:request"]),
    (cards.ENGLISH, 10, [customer_tools.SHOW_ALL, "handoff:request"]),
    (cards.ENGLISH, 11, ["handoff:request"]),
    (cards.ROMAN_URDU, 1, [customer_tools.SHOW_ALL, "handoff:request"]),
])
def test_entry_question_controls_browsing_and_uses_the_agencys_own_example(
        language, size, expected):
    binding = customer_tools.CustomerBinding(
        None, SimpleNamespace(messages=()), None, None, (), language=language)
    body = binding.entry_question([("id", "IMP-101", "Sector 13B")] * size)["interactive"]
    assert [button["reply"]["id"] for button in body["action"]["buttons"]] == expected
    assert ("Sector 13B" in body["body"]["text"]) is bool(size)


def test_browse_uses_grounded_cards_and_tracks_every_listing_including_overflow(monkeypatch):
    inventory = [(str(i), f"DH6-{i:03d}", "DHA Phase 6") for i in range(1, 11)]
    listings = [
        cards.Listing(code, "sale", "plot", 4_000_000, 125, "sq_yd", 125, None, None,
                      None, place, None)
        for _, code, place in inventory
    ]
    monkeypatch.setattr(customer_tools, "tenant_transaction", lambda *_: nullcontext())
    monkeypatch.setattr(customer_tools.search, "public_inventory", lambda _: inventory)
    recorded = []
    monkeypatch.setattr(
        customer_tools.search, "record_inventory_browse",
        lambda conn, agency, conversation, version, count: recorded.append((version, count)) or "run-id")
    monkeypatch.setattr(cards, "load_listings", lambda conn, agency, codes: listings)
    monkeypatch.setattr(cards, "fallback_status", lambda *_: (True, None))
    turn = SimpleNamespace(id="turn", agency_id="agency", messages=(), conversation_id="chat")
    binding = customer_tools.CustomerBinding(
        SimpleNamespace(execute=lambda _: None), turn, None, None, (), language=cards.ENGLISH)
    service = SimpleNamespace(inventory_browse_version=lambda *_: 1)
    result, = binding.tap(customer_tools.SHOW_ALL, service)

    assert recorded == [(1, 10)]
    *visible, shown = result.payloads
    assert not grounding.check_payloads(visible, binding.facts, None)
    assert shown["search_run_id"] == "run-id"
    assert [row[2] for row in shown["items"]] == [code for _, code, _ in inventory]
    assert len(visible[-1]["interactive"]["action"]["sections"][0]["rows"]) == 5



@pytest.mark.parametrize("prior_card", [False, True])
@pytest.mark.parametrize("referral", [False, True])
def test_generic_entry_shortcuts_for_fresh_chat_or_referral(monkeypatch, prior_card, referral):
    body = "Hello! Can I get more info on this?"
    msg = SimpleNamespace(id="message", type="text", text=body, context_wamid=None)
    turn = SimpleNamespace(id="turn", route="customer", agency_id="agency",
                           conversation_id="chat", messages=(msg,))
    inventory = [("id", "DH6-101", "DHA Phase 6")]
    monkeypatch.setattr(customer_tools, "tenant_transaction", lambda *_: nullcontext())
    monkeypatch.setattr(grounding, "place_mentions", lambda *_: ())
    monkeypatch.setattr(customer_tools.search, "public_inventory", lambda _: inventory)
    conn = SimpleNamespace(
        execute=lambda statement, *_: SimpleNamespace(
            fetchone=lambda: (referral if "FROM message m" in statement else prior_card,)))
    service = SimpleNamespace(binding=lambda *_: object(),
                              cache=SimpleNamespace(get=lambda: object()))
    engine = TurnEngine(None, None, None, requirements=service, entry_clarification=True)

    result = engine._customer_shortcut(conn, turn, body)
    if prior_card and not referral:
        assert result is None
    else:
        assert len(result) == 1
        body = whatsapp.summary(result[0])
        buttons = result[0]["interactive"]["action"]["buttons"]
        assert [x["reply"]["id"] for x in buttons] == [
            customer_tools.SHOW_ALL, "handoff:request"]
        if referral:
            assert body == "How can we help with this Facebook post?"
        else:
            assert "DHA Phase 6" in body
            assert "Which property" in body


@pytest.mark.parametrize("handoff", [False, True])
def test_siddiq_listing_choices_show_public_sector_in_each_row(monkeypatch, handoff):
    items = (references.Item(1, "id1", "IMP-104"), references.Item(2, "id2", "IMP-105"))
    listing = cards.Listing("IMP-104", "sale", "plot", 2_900_000, 125, "sq_yd", 125,
                            None, None, None, "DHA City Karachi Sector 14D", None)
    monkeypatch.setattr(cards, "load_listings", lambda *_: [listing])
    turn = SimpleNamespace(agency_id="agency", messages=())
    binding = customer_tools.CustomerBinding(None, turn, None, None, (), language=cards.ENGLISH)
    result = (binding._which_handoff(items, "agent") if handoff else
              binding._which("get_property", references.Ref(references.AMBIGUOUS, items), "listing"))
    rows = result.payloads[0]["interactive"]["action"]["sections"][0]["rows"]
    assert rows[0]["title"] == "#1 · IMP-104"
    assert rows[0]["description"] == "DHA City Karachi Sector 14D"
    assert "description" not in rows[1]
    if handoff:
        assert rows[-1]["title"] == "All of them"
    assert not grounding.check_payloads(result.payloads, binding.facts)
