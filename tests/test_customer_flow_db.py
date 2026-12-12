"""Task 10.1 slices T3-T8 through the real worker, orchestrator, turn engine and outbound
path (disposable PostgreSQL, restricted manzil_app login, RLS on): references, photos,
details, taps in code, notes before cards, one question per turn and the grounding check.
Gemini is a fake transport; WhatsApp is the FakeClient. All data is fictional."""

# ruff: noqa: F811  (tests take the imported st fixture as a parameter)

import json
import threading
import time
from types import SimpleNamespace

import psycopg
import pytest

from app import ai_tools, customer_tools, grounding, turn_engine, whatsapp
from app.handlers import make_handlers
from app.turn_engine import TEMPLATES, TEMPLATES_EN
from app.worker import Worker
from tests.test_customer_search_db import (
    SCENARIO_1,
    SCENARIO_1_PATCH,
    SCENARIO_2,
    SCENARIO_2_PATCH,
    search_turn,
    sent_text,
    shown_rows,
)
from tests.test_requirements_db import p, st  # noqa: F401  (st: the 7.3 worker fixture)
from tests.test_search_db import CUSTOMER_A, CUSTOMER_B, conversation
from tests.test_turn_engine import answer, text, tool, tools_answer

_n = iter(range(1, 10_000))


def tap(st, reply_id, sender=CUSTOMER_B, context=None, title="Tap"):
    """A customer tap; no model step is scripted, so a model call would fail the turn."""
    before = len(st.client.sent)
    message = {"from": sender, "id": f"wamid.TAP{next(_n)}", "timestamp": str(int(time.time())),
               "type": "interactive",
               "interactive": {"type": "button_reply",
                               "button_reply": {"id": reply_id, "title": title}}}
    if context:
        message["context"] = {"id": context}
    st.deliver(message)
    st.drain()
    return [payload for _, payload in st.client.sent[before:]]


def turn(st, body, *calls, sender=CUSTOMER_B, context=None):
    """One customer text turn whose model makes these tool calls, one round each."""
    before = len(st.client.sent)
    for n, (name, args) in enumerate(calls):
        st.script.append(tools_answer(tool(name, args, call_id=f"call-{n}")))
    stop = answer()
    st.script.append(stop)
    message = text(body, sender=sender)
    if context:
        message["context"] = {"id": context}
    st.deliver(message)
    st.drain()
    # No-tool turns retain their sentinel for no-model/hand-off gate assertions.
    if calls and st.script and st.script[0] is stop:
        st.script.pop(0)  # All scripted tools ran; a completed search needs no STOP round.
    return [payload for _, payload in st.client.sent[before:]]


def latest_shown(st, sender=CUSTOMER_B):
    """[code] of the latest search with shown items, in position order."""
    return [r[0] for r in st.query(
        "SELECT p.listing_code FROM shown_item s JOIN property p ON p.id = s.property_id "
        "WHERE s.search_run_id = (SELECT search_run_id FROM shown_item WHERE conversation_id "
        "= %s ORDER BY shown_at DESC LIMIT 1) ORDER BY s.position",
        (conversation(st, sender),))]


def position_of(st, code, sender=CUSTOMER_B):
    return next(n for n, c, _ in shown_rows(st, sender) if c == code)


def button_ids(payload):
    action = payload.get("interactive", {}).get("action", {})
    return ([b["reply"]["id"] for b in action.get("buttons", [])]
            + [r["id"] for s in action.get("sections", []) for r in s["rows"]])


def add_photos(st, code, count):
    """Stored listing photos with a valid cached WhatsApp id (no upload needed)."""
    with psycopg.connect(st.admin_url, autocommit=True) as admin:
        pid = admin.execute("SELECT id FROM property WHERE agency_id = %s AND listing_code = %s",
                            (st.agency, code)).fetchone()[0]
        for n in range(count):
            admin.execute(
                "INSERT INTO property_media (agency_id, property_id, original_key, "
                "wa_image_key, sort_order, wa_media_id, wa_media_expires_at) VALUES "
                "(%s, %s, %s, %s, %s, %s, now() + interval '25 days')",
                (st.agency, pid, f"tenant/x/{code}-{n}.jpg", f"tenant/x/{code}-{n}-wa.jpg",
                 n, f"media-{code}-{n}"))


@pytest.fixture
def ps(st):
    """st whose worker has media storage configured (photos go out by their cached id;
    nothing is uploaded, so the storage object is never used)."""
    settings = SimpleNamespace(meta_access_token="unused", meta_api_version="v25.0",
                               s3_bucket=None, site_address="demo.example")
    handlers = make_handlers(settings, client_factory=lambda pnid: st.client,
                             engine=st.engine, speech_service=st.speech, storage=object())
    worker = Worker(st.app_url, [st.agency], handlers, threading.Event(), backoff=lambda n: 0)
    drain = st.drain
    st.drain = lambda: [None for _ in iter(worker.run_once, False)]
    yield st
    st.drain = drain
    worker.close()


def scenario_2(st):
    return search_turn(st, SCENARIO_2, SCENARIO_2_PATCH, CUSTOMER_B)


def images(payloads):
    return [(pl["image"]["id"], pl["image"]["caption"]) for pl in payloads
            if pl["type"] == "image"]


# --- notes before cards, language, no repetition ---------------------------------------

def test_scenario_1_sends_no_note_the_results_line_already_says(st):
    payloads = search_turn(st, SCENARIO_1, SCENARIO_1_PATCH, CUSTOMER_A)
    assert sent_text(payloads[:1]).startswith("Here are offices for rent in Karachi")
    assert TEMPLATES["requirements_saved"] not in sent_text(payloads)
    assert TEMPLATES_EN["requirements_saved"] not in sent_text(payloads)


def test_plain_search_finishes_after_two_calls_through_worker_and_gateway(st):
    st.script += [tools_answer(tool("update_requirements", {"patch": SCENARIO_1_PATCH})),
                  tools_answer(tool("search_properties"))]
    st.deliver(text("office on rent in Karachi, around 5 lakh per month", sender=CUSTOMER_A))
    st.drain()
    assert len(st.requests) == 2 and st.script == []
    assert set(latest_shown(st, CUSTOMER_A)) == {"DH6-108", "PEC-101", "SHF-101"}
    assert "Here are offices for rent in Karachi" in sent_text([p for _, p in st.client.sent])
    assert st.query("SELECT count(*) FROM usage_event WHERE operation='L1'") == [(2,)]
    assert st.query("SELECT status FROM conversation_turn") == [("replied",)]


def test_search_with_another_requested_action_still_continues_through_worker(st):
    st.script += [tools_answer(tool("update_requirements", {"patch": SCENARIO_1_PATCH})),
                  tools_answer(tool("search_properties")), answer()]
    st.deliver(text("office on rent in Karachi, around 5 lakh per month and send photos",
                    sender=CUSTOMER_A))
    st.drain()
    assert len(st.requests) == 3 and st.script == []
    assert set(latest_shown(st, CUSTOMER_A)) == {"DH6-108", "PEC-101", "SHF-101"}


def test_misbucketed_location_can_be_repaired_without_false_unknown_place_reply(st):
    bad = [p('purpose', 'set', 'on rent'), p('property_types', 'set', 'office'),
           p('location', 'set', 'office on rent in Karachi'),
           p('location', 'set', 'around 5 lakh per month')]
    payloads = turn(st, SCENARIO_1,
                    ('update_requirements', {'patch': bad}),
                    ('update_requirements', {'patch': SCENARIO_1_PATCH}),
                    ('search_properties', {}), sender=CUSTOMER_A)
    assert set(latest_shown(st, CUSTOMER_A)) == {'DH6-108', 'PEC-101', 'SHF-101'}
    said = sent_text(payloads)
    assert 'Here are offices for rent in Karachi' in said
    assert "couldn't find" not in said and 'Please describe' not in said
    ops = st.query('SELECT ops FROM requirement_patch_log WHERE conversation_id=%s',
                   (conversation(st, CUSTOMER_A),))
    assert all(e.get('raw_span') not in ('office on rent in Karachi', 'around 5 lakh per month')
               for (entries,) in ops for e in entries if e.get('slot') == 'location')


def test_misbucketed_place_holds_search_even_when_other_slots_are_updated(st):
    payloads = turn(st, SCENARIO_1,
                    ('update_requirements', {'patch': [p('location', 'set', 'office on rent in Karachi')]}),
                    ('update_requirements', {'patch': [p('budget', 'set', 'around 5 lakh per month')]}),
                    ('search_properties', {}), sender=CUSTOMER_A)
    assert latest_shown(st, CUSTOMER_A) == []
    assert 'matching listings' not in sent_text(payloads)


def test_misbucketed_location_rejects_whole_patch_without_partial_requirement_writes(st):
    turn(st, SCENARIO_1, ('update_requirements', {'patch': [
        p('purpose', 'set', 'on rent'), p('property_types', 'set', 'office'),
        p('budget', 'set', 'around 5 lakh per month'),
        p('location', 'set', 'office on rent in Karachi')]}), sender=CUSTOMER_A)
    assert st.query('SELECT count(*) FROM requirement_patch_log')[0][0] == 0
    assert st.query('SELECT count(*) FROM search_run')[0][0] == 0


def test_bad_location_repair_cannot_search_previous_filters(st):
    search_turn(st, SCENARIO_1, SCENARIO_1_PATCH, CUSTOMER_A)
    before = st.query('SELECT count(*) FROM search_run')[0][0]
    payloads = turn(st, SCENARIO_1,
                    ('update_requirements', {'patch': [p('location', 'set', 'office on rent in Karachi')]}),
                    ('search_properties', {}), sender=CUSTOMER_A)
    assert st.query('SELECT count(*) FROM search_run')[0][0] == before
    assert 'DH6-108' not in sent_text(payloads)


def test_unknown_qualified_place_cannot_be_repaired_by_dropping_its_phase(st):
    turn(st, 'Gulshan-e-Iqbal Block 13 mein ghar 90 lakh tak',
         ('update_requirements', {'patch': [p('location', 'set', 'Gulshan-e-Iqbal Block 13'),
              p('property_types', 'set', 'ghar'), p('budget', 'set', '90 lakh tak')]}))
    before = st.state()[1]['location']
    searches = st.query('SELECT count(*) FROM search_run')[0][0]
    body = 'Bahria Town Phase 8 mein 2 bed DD 3 bathroom park facing'
    reply = turn(st, body,
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town Phase 8'),
             p('beds_min', 'set', '2 bed'), p('baths_min', 'set', '3 bathroom')]}),
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town Phase 8')]}),
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town')]}),
        ('search_properties', {}))
    assert st.state()[1]['location'] == before
    assert st.state()[1]['beds_min']['value'] == 2
    assert st.state()[1]['baths_min']['value'] == 3
    assert st.query('SELECT count(*) FROM search_run')[0][0] == searches
    assert 'BTK-101' not in sent_text(reply)


def test_parent_place_only_cannot_omit_an_adjacent_phase_before_first_resolution(st):
    reply = turn(st, 'Bahria Town Phase 8 mein ghar chahiye',
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town'),
             p('property_types', 'set', 'ghar')]}), ('search_properties', {}))
    assert not st.query('SELECT id FROM search_run')
    assert not st.query('SELECT id FROM requirement_patch_log')
    assert 'BTK-101' not in sent_text(reply)


def test_a_complete_grounded_alternative_can_repair_the_place(st):
    reply = turn(st, 'Bahria Town Phase 8 ya Defence Phase 8 mein ghar 90 lakh tak',
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town Phase 8'),
             p('property_types', 'set', 'ghar'), p('budget', 'set', '90 lakh tak')]}),
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town')]}),
        ('update_requirements', {'patch': [p('location', 'set', 'Defence Phase 8')]}),
        ('search_properties', {}))
    assert st.state()[1]['location']['raw'] == 'Defence Phase 8'
    assert 'DHA Phase 8' in sent_text(reply)
    assert 'BTK-101' not in sent_text(reply)


def test_a_later_customer_turn_can_explicitly_choose_the_broader_area(st):
    turn(st, 'Bahria Town Phase 8 mein ghar 90 lakh tak',
        ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town Phase 8'),
             p('property_types', 'set', 'ghar'), p('budget', 'set', '90 lakh tak')]}))
    turn(st, 'Bahria Town', ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town')]}))
    assert st.state()[1]['location']['raw'] == 'Bahria Town'


def test_retry_history_still_blocks_an_unscoped_child_of_the_unknown_place(st, monkeypatch):
    scenario_2(st)
    version, state = st.state()
    searches = st.query('SELECT count(*) FROM search_run')[0][0]
    load = customer_tools.CustomerBinding._location_spans

    def reload_from_audit(binding):
        binding.location_spans = None
        return load(binding)

    monkeypatch.setattr(customer_tools.CustomerBinding, '_location_spans', reload_from_audit)
    turn(st, 'Bahria Town Phase 8 mein ghar',
         ('update_requirements', {'patch': [p('location', 'set', 'Bahria Town Phase 8')]}),
         ('update_requirements', {'patch': [p('location', 'set', 'Phase 8')]}),
         ('search_properties', {}))
    assert st.state()[0] == version + 1  # only the original unknown attempt was recorded
    assert st.state()[1]['location'] == state['location']
    assert st.query('SELECT count(*) FROM search_run')[0][0] == searches


def test_an_inferred_purpose_note_comes_before_the_cards_and_is_said_once(st):
    payloads = search_turn(st, "DHA Phase 6 mein ghar, 8 crore tak", [
        p("location", "set", "DHA Phase 6"), p("property_types", "set", "ghar"),
        p("budget", "set", "8 crore tak")], CUSTOMER_B)
    first = payloads[0]
    assert first["type"] == "text"
    assert first["text"]["body"] == TEMPLATES["purpose_inferred"].format(purpose="khareedna")
    assert "Ye khareedne ke options hain" not in sent_text(payloads[1:])  # D5: not twice
    assert shown_rows(st, CUSTOMER_B)


def test_an_english_customer_gets_english_notes(st):
    payloads = turn(st, "I want a house in Defence City please",
                    ("update_requirements", {"patch": [
                        p("location", "set", "Defence City")]}), sender=CUSTOMER_A)
    body = sent_text(payloads)
    assert body.startswith("I couldn't find that place")
    assert "mujhe nahi mili" not in body


# --- one question per turn (pending clarification) --------------------------------------

def test_an_ambiguous_place_is_asked_once_with_working_buttons(st):
    payloads = turn(st, "P6 mein ghar", ("update_requirements", {"patch": [
        p("location", "set", "P6"), p("property_types", "set", "ghar")]}),
        ("search_properties", {}))
    questions = [pl for pl in payloads if pl["type"] == "interactive"]
    assert len(questions) == 1 and not shown_rows(st, CUSTOMER_B)
    assert "Aap ka matlab kaunsa hai" not in sent_text(payloads)  # the 7.3 text question
    ids = button_ids(questions[0])
    assert ids[0] == "clarify:location:0"

    reply = tap(st, ids[0])
    assert st.pending()[0][1] == "resolved"
    assert len(st.nodes()) == 1  # the chosen candidate is the location now
    # The search ran on the answer and asks the next single question (purpose) with buttons.
    assert [pl["type"] for pl in reply] == ["text", "interactive"]
    assert button_ids(reply[1]) == ["clarify:purpose:sale", "clarify:purpose:rent"]


def test_another_place_closes_the_question_and_asks_for_the_area(st):
    turn(st, "P6 mein ghar", ("update_requirements", {"patch": [
        p("location", "set", "P6"), p("property_types", "set", "ghar")]}),
        ("search_properties", {}))
    reply = tap(st, "clarify:location:none")
    assert [r[1] for r in st.pending()] == ["cancelled"]
    assert len([pl for pl in reply if pl["type"] in ("text", "interactive")]) == 1


def test_a_purpose_button_answers_the_purpose_question(st):
    turn(st, "30 lakh ka ghar DHA Phase 6 mein", ("update_requirements", {"patch": [
        p("budget", "set", "30 lakh"), p("property_types", "set", "ghar"),
        p("location", "set", "DHA Phase 6")]}), ("search_properties", {}))
    assert [r[:2] for r in st.pending()] == [("purpose", "open")]
    tap(st, "clarify:purpose:rent")
    assert st.state()[1]["purpose"]["value"] == "rent"
    assert [r[1] for r in st.pending()] == ["resolved"]


def test_the_search_gates_purpose_buttons_set_the_purpose_and_search(st):
    """Live 2026-10-18: a search with no purpose asks buy or rent with buttons but opens no
    question row, and every tap only asked again."""
    first = turn(st, "DHA Phase 6 mein ghar chahiye", ("update_requirements", {"patch": [
        p("location", "set", "DHA Phase 6"), p("property_types", "set", "ghar")]}),
        ("search_properties", {}))
    questions = [pl for pl in first if pl["type"] == "interactive"]
    assert [button_ids(q) for q in questions] == [["clarify:purpose:sale", "clarify:purpose:rent"]]
    assert st.pending() == []
    reply = tap(st, "clarify:purpose:sale")
    assert st.state()[1]["purpose"]["value"] == "sale"
    assert set(latest_shown(st)) == {"DH6-101", "DH6-102", "DH6-103", "DH6-104"}
    assert "Ji, DHA Phase 6 mein ghar, khareedne ke liye" in sent_text(reply)


def test_a_stale_clarify_tap_changes_nothing(st):
    scenario_2(st)
    version = st.state()[0]
    reply = tap(st, "clarify:location:0")
    assert st.state()[0] == version
    assert sent_text(reply) == TEMPLATES["echo_stale"]


# --- references + photos (3a) ------------------------------------------------------------

def test_scenario_3a_sends_card_2s_unsent_photos_in_order_with_the_id(ps):
    st = ps
    add_photos(st, "DH6-102", 3)
    scenario_2(st)
    n = position_of(st, "DH6-102")
    first = turn(st, f"Property {n} ki aur pictures", ("send_property_photos", {}))
    assert images(first) == [(f"media-DH6-102-{i}", f"#{n} · DH6-102") for i in range(3)]
    assert [pl for pl in first if pl["type"] == "text"] == []   # no "Shukriya!" fallback first
    assert len(st.query("SELECT 1 FROM media_sent")) == 3
    assert st.query("SELECT selected_via FROM focus") == [("position",)]

    again = turn(st, f"Property {n} ki aur pictures", ("send_property_photos", {}))
    assert images(again) == []
    assert sent_text(again) == TEMPLATES["no_more_photos"].format(ref=f"#{n} · DH6-102")


def test_photos_follow_the_photos_cap_and_the_next_ask_sends_the_rest(ps):
    st = ps
    add_photos(st, "DH6-101", customer_tools.PHOTOS_PER_ASK + 2)
    scenario_2(st)
    n = position_of(st, "DH6-101")
    first = turn(st, f"#{n} ki photos", ("send_property_photos", {"position": n}))
    second = turn(st, f"#{n} ki aur photos", ("send_property_photos", {"position": n}))
    assert len(images(first)) == customer_tools.PHOTOS_PER_ASK and len(images(second)) == 2


def test_an_unclear_reference_asks_with_a_list_of_the_shown_listings(st):
    scenario_2(st)
    payloads = turn(st, "aur pictures bhejo", ("send_property_photos", {}))
    [question] = payloads
    rows = button_ids(question)
    assert sorted(rows) == sorted(f"photos:{c}" for c in ("DH6-101", "DH6-102", "DH7-101"))


def test_a_quoted_card_resolves_to_its_listing(ps):
    st = ps
    add_photos(st, "DH7-101", 1)
    before = len(st.client.sent)
    scenario_2(st)
    sent = st.client.sent[before:]
    card = next(i for i, (_, pl) in enumerate(sent, before + 1)
                if "photos:DH7-101" in repr(pl))
    payloads = turn(st, "is ki aur pictures", ("send_property_photos", {}),
                    context=f"wamid.OUT{card}")
    assert [c for _, c in images(payloads)] == [f"#{position_of(st, 'DH7-101')} · DH7-101"]
    assert st.query("SELECT selected_via FROM focus") == [("quote",)]


def test_the_photos_card_button_sends_photos_in_code(ps):
    st = ps
    add_photos(st, "DH6-101", 1)
    scenario_2(st)
    payloads = tap(st, "photos:DH6-101")
    assert [i for i, _ in images(payloads)] == ["media-DH6-101-0"]
    assert st.query("SELECT selected_via FROM focus") == [("button",)]


# --- details (get_property) + other taps -------------------------------------------------

def test_a_question_about_a_listing_is_answered_from_its_row_or_the_agent(st):
    scenario_2(st)
    n = position_of(st, "DH6-101")
    payloads = turn(st, f"Property {n} ke documents clear hain?", ("get_property", {}))
    [reply] = payloads
    assert reply["interactive"]["body"]["text"].startswith("Documents aur legal")
    assert button_ids(reply) == ["handoff:request"]


def test_listing_taps_are_answered_in_code(st):
    # visit: and handoff:request open a handoff (Task 11.1, tests/test_handoff_db.py).
    scenario_2(st)
    assert "DH6-102" in sent_text(tap(st, "listing:DH6-102"))


# --- no-match taps (3b / 3c) -------------------------------------------------------------

def cheaper(st):
    scenario_2(st)
    return search_turn(st, "Kuch sasta dikhao", [p("budget", "relative", "Kuch sasta")],
                       CUSTOMER_B)


def test_a_restated_budget_after_cheaper_shows_the_listings_again(st):
    """Live 2026-10-17: after 3b, the typed scenario 2 found nothing (still excluded)."""
    cheaper(st)
    again = search_turn(st, SCENARIO_2, SCENARIO_2_PATCH, CUSTOMER_B)
    said = " ".join(json.dumps(pl, ensure_ascii=False) for pl in again)
    assert "DH6-101" in said and "DH6-102" in said


def test_scenario_3b_cheaper_is_an_honest_no_match_with_three_buttons(st):
    [reply] = cheaper(st)
    assert button_ids(reply) == ["nomatch:nearby", "nomatch:budget", "handoff:request"]
    said = sent_text([reply])
    assert "Yahan price 7.8 crore se shuru hoti hai." in said and "9.5 crore" not in said
    assert st.state()[1]["budget"]["value"]["max"] <= 80_000_000  # never raised


def test_cheaper_search_cannot_reuse_old_filters_when_model_skips_update(st):
    scenario_2(st)
    previous_version, old = st.state()
    payloads = turn(st, "Kuch sasta dikhao", ("search_properties", {}))
    version, slots = st.state()
    assert version == previous_version + 1
    assert slots["budget"]["value"]["max"] == 72_750_000
    assert slots["budget"]["value"]["relative"] == "cheaper"
    assert len(slots["excluded_property_ids"]["value"]) == 3
    assert slots["location"] == old["location"]
    assert slots["size"] == old["size"]
    assert len(payloads) == 1
    assert "Yahan price 7.8 crore se shuru hoti hai." in sent_text(payloads)
    assert button_ids(payloads[0]) == ["nomatch:nearby", "nomatch:budget", "handoff:request"]
    assert not images(payloads)


def test_repeated_search_calls_apply_the_cheaper_update_only_once(st):
    scenario_2(st)
    version = st.state()[0]
    turn(st, "Kuch sasta dikhao", ("search_properties", {}), ("search_properties", {}))
    assert st.state()[0] == version + 1


def test_explicit_cheaper_update_is_not_applied_again_before_search(st):
    scenario_2(st)
    version = st.state()[0]
    turn(st, "Kuch sasta dikhao",
         ("update_requirements", {"patch": [p("budget", "relative", "Kuch sasta")]}),
         ("search_properties", {}))
    assert st.state()[0] == version + 1


def test_cheaper_without_a_shown_search_asks_instead_of_using_old_budget(st):
    payloads = turn(st, "Kuch sasta dikhao", ("search_properties", {}))
    assert not st.query("SELECT id FROM search_run")
    assert not latest_shown(st)
    assert "budget" in sent_text(payloads).lower()


def test_a_failed_cheaper_update_never_searches_the_old_filters(st, monkeypatch):
    scenario_2(st)
    searches = st.query("SELECT count(*) FROM search_run")[0][0]
    monkeypatch.setattr(st.engine.requirements, "apply", lambda *a, **kw: ai_tools.ToolResult(
        "update_requirements", False, {"status": "error"}, error="gazetteer_unavailable"))
    payloads = turn(st, "Kuch sasta dikhao", ("search_properties", {}))
    assert st.query("SELECT count(*) FROM search_run")[0][0] == searches
    assert "DH6-102" not in sent_text(payloads)


def test_a_negated_cheaper_request_does_not_change_the_budget_in_code(st):
    scenario_2(st)
    version, slots = st.state()
    turn(st, "sasta nahi chahiye", ("search_properties", {}))
    assert st.state() == (version, slots)


def test_phase8_after_repaired_cheaper_search_retains_the_cap_and_adds_the_area(st):
    scenario_2(st)
    turn(st, "Kuch sasta dikhao", ("search_properties", {}))
    cap = st.state()[1]["budget"]["value"]["max"]
    payloads = turn(st, "Phase 8 mein bhi dekho",
                    ("update_requirements", {"patch": [p("location", "add", "Phase 8")]}),
                    ("search_properties", {}))
    assert st.state()[1]["budget"]["value"]["max"] == cap
    assert set(latest_shown(st)) == {"DH8-102", "DH8-101"}
    assert "budget se thoda upar" in sent_text(payloads)


def test_the_budget_button_asks_for_a_new_maximum(st):
    cheaper(st)
    budget = st.state()[1]["budget"]
    assert sent_text(tap(st, "nomatch:budget")) == TEMPLATES["budget_ask_sale"]
    assert st.state()[1]["budget"] == budget


def test_the_nearby_button_adds_only_configured_neighbours_with_labels(st):
    search_turn(st, "DHA Phase 6 mein 500 gaz ka ghar, budget 7 crore tak", [
        p("location", "set", "DHA Phase 6"), p("size", "set", "500 gaz"),
        p("property_types", "set", "ghar"), p("budget", "set", "budget 7 crore tak")],
        CUSTOMER_B)
    reply = tap(st, "nomatch:nearby")
    body = sent_text(reply)
    assert "qareeb" in body
    assert st.state()[1]["location"]["value"]["nodes"] == [st.ids["dha-ph6"]]  # unchanged


def test_the_nearby_button_without_configured_neighbours_asks_which_areas(st):
    search_turn(st, "Clifton mein flat 10 crore tak", [
        p("location", "set", "Clifton"), p("property_types", "set", "flat"),
        p("budget", "set", "10 crore tak")], CUSTOMER_B)
    assert sent_text(tap(st, "nomatch:nearby")) == TEMPLATES["nearby_ask"]


def test_scenario_3c_phase_8_added_after_cheaper(st):
    cheaper(st)
    payloads = search_turn(st, "Phase 8 mein bhi dekho", [p("location", "add", "Phase 8")],
                           CUSTOMER_B)
    assert latest_shown(st) == ["DH8-102", "DH8-101"]
    assert "budget se thoda upar" in sent_text(payloads)


def test_bhi_adds_the_place_even_when_the_model_says_set(st):
    """Live 2026-10-18: the header said "DHA Phase 8" only; Phase 6 had been replaced."""
    cheaper(st)
    payloads = search_turn(st, "Phase 8 mai bhi dekhoa", [p("location", "set", "Phase 8")],
                           CUSTOMER_B)
    assert st.state()[1]["location"]["value"]["nodes"] == [st.ids["dha-ph6"], st.ids["dha-ph8"]]
    assert "DHA Phase 6 / DHA Phase 8" in sent_text(payloads)
    assert latest_shown(st) == ["DH8-102", "DH8-101"]


def test_a_retried_tap_turn_sends_its_stored_plan_only(st):
    cheaper(st)
    tap(st, "nomatch:budget")
    turn_id = st.query("SELECT id FROM conversation_turn ORDER BY created_at DESC LIMIT 1")[0][0]
    plan = st.query("SELECT reply_plan FROM conversation_turn WHERE id = %s", (turn_id,))[0][0]
    assert plan == [whatsapp.text(TEMPLATES["budget_ask_sale"])]


# --- a reply is never only "noted"; a place that was not found holds the search ----------
# Live 2026-10-18 (customer manual test, F-10 / F-5).

def typed_only(st, body, sender=CUSTOMER_B):
    """A customer text that must not reach the model (no script entry is added)."""
    before = len(st.client.sent)
    st.deliver(text(body, sender=sender))
    st.drain()
    return [payload for _, payload in st.client.sent[before:]]


def test_an_active_code_asked_for_by_itself_gets_its_card_without_the_model(st):
    """Live 2026-10-18: "DH6-103 dikhao" re-sent the stored search's no-match."""
    cheaper(st)
    calls = len(st.requests)
    said = sent_text(typed_only(st, "DH6-103 dikhao"))
    assert "DH6-103" in said and "9.5 crore" in said and "available nahi" not in said
    assert len(st.requests) == calls


@pytest.mark.parametrize("code", ["DH6-105", "DH6-106", "DH6-999"])
def test_a_hidden_or_unknown_code_gets_one_fixed_line_and_no_status(st, code):
    scenario_2(st)
    said = sent_text(typed_only(st, f"{code} dikhao"))
    assert said == f"{code} abhi available nahi."
    assert not {"7.2", "7.9", "sold", "reserved", "token"} & set(said.lower().replace(".", " ")
                                                                  .split())


def test_an_english_customer_gets_the_english_line(st):
    scenario_2(st)
    assert sent_text(typed_only(st, "show me DH6-105 please")) == (
        "DH6-105 is not available right now.")


@pytest.mark.parametrize("status", ["sold", "reserved", "withdrawn"])
def test_previously_shown_listing_that_became_hidden_gets_unavailable(st, status):
    scenario_2(st)
    assert "DH6-101" in latest_shown(st)
    st.query("UPDATE property SET status=%s WHERE listing_code='DH6-101' RETURNING id", (status,))
    calls = len(st.requests)
    reply = typed_only(st, "DH6-101")
    assert reply[0]["interactive"]["body"]["text"] == "DH6-101 abhi available nahi."
    assert button_ids(reply[0]) == ["similar:DH6-101"]
    assert len(st.requests) == calls
    reply = tap(st, "listing:DH6-101")
    assert reply[0]["interactive"]["body"]["text"] == "DH6-101 abhi available nahi."
    assert button_ids(reply[0]) == ["similar:DH6-101"]


def purpose_buttons(payloads):
    return [button_ids(pl) for pl in payloads if pl["type"] == "interactive"]


def test_a_message_that_only_saves_a_requirement_is_asked_for_the_rest(st, caplog):
    """"Ghar chahiye" got only "note kar liya: ghar." and the customer was never asked."""
    caplog.set_level("INFO")
    reply = turn(st, "Ghar chahiye", ("update_requirements", {"patch": [
        p("property_types", "set", "ghar")]}))
    assert sent_text(reply).startswith("Theek hai, note kar liya: ghar.")
    assert purpose_buttons(reply) == [["clarify:purpose:sale", "clarify:purpose:rent"]]
    assert any("done/stop_search" in r.getMessage() for r in caplog.records)


def test_a_complete_request_that_was_only_saved_is_answered_with_its_listings(st):
    reply = turn(st, SCENARIO_2, ("update_requirements", {"patch": SCENARIO_2_PATCH}))
    assert set(latest_shown(st)) == {"DH6-101", "DH6-102", "DH7-101"}
    assert "Ji, DHA Phase 6 mein 500 gaz ghar, khareedne ke liye, 8 crore tak" in sent_text(reply)


def test_a_reply_that_already_asks_is_not_searched_again(st, caplog):
    caplog.set_level("INFO")
    reply = turn(st, "30 lakh ka ghar DHA Phase 6 mein", ("update_requirements", {"patch": [
        p("budget", "set", "30 lakh"), p("property_types", "set", "ghar"),
        p("location", "set", "DHA Phase 6")]}))
    assert TEMPLATES["purpose_ask"] in sent_text(reply)
    assert any("done/stop," in r.getMessage() for r in caplog.records)


def test_a_place_that_is_out_of_coverage_holds_the_search(st):
    scenario_2(st)
    runs = st.query("SELECT count(*) FROM search_run")[0][0]
    reply = turn(st, "Lahore mein ghar chahiye", ("update_requirements", {"patch": [
        p("location", "set", "Lahore")]}), ("search_properties", {}))
    assert sent_text(reply) == TEMPLATES["location_out_of_coverage"].format(
        city="Karachi", other="Lahore")
    assert st.query("SELECT count(*) FROM search_run")[0][0] == runs
    assert st.state()[1]["location"]["value"]["nodes"] == [st.ids["dha-ph6"]]   # unchanged


def test_a_place_that_was_not_found_never_searches_the_old_one(st):
    scenario_2(st)
    runs = st.query("SELECT count(*) FROM search_run")[0][0]
    reply = turn(st, "Block 6 mein flat chahiye", ("update_requirements", {"patch": [
        p("location", "set", "Block 6 mein"), p("property_types", "set", "flat")]}),
        ("search_properties", {}))
    said = sent_text(reply)
    assert "DHA Defence mein ye jagah mujhe nahi mili" in said
    assert "is se kam price" not in said and "500 gaz" not in said
    assert st.query("SELECT count(*) FROM search_run")[0][0] == runs


def test_a_new_type_after_cheaper_has_neither_the_old_cap_nor_the_gaz_size(st):
    """Live 2026-10-18: "flat chahiye" after "Kuch sasta" searched "is se kam price ka
    500 gaz flat"."""
    cheaper(st)
    reply = turn(st, "flat chahiye", ("update_requirements", {"patch": [
        p("property_types", "set", "flat")]}), ("search_properties", {}))
    said = sent_text(reply)
    assert "is se kam price" not in said and "500 gaz" not in said
    assert TEMPLATES["size_ask"] in said          # the size is asked; the search waits for it
    slots = st.state()[1]
    assert slots["budget"]["value"]["max"] == 80_000_000
    assert "excluded_property_ids" not in slots and "size" not in slots


def test_a_found_place_next_to_a_missing_one_still_searches(st):
    reply = turn(st, "Clifton aur Lahore mein flat", ("update_requirements", {"patch": [
        p("location", "set", "Clifton aur Lahore"), p("property_types", "set", "flat")]}),
        ("search_properties", {}))
    assert "Lahore" in sent_text(reply)
    assert purpose_buttons(reply) == [["clarify:purpose:sale", "clarify:purpose:rent"]]


# --- grounding (D4) ---------------------------------------------------------------------

def test_a_card_stating_an_unsupported_price_is_replaced_by_agent_confirm(st):
    facts = grounding.Facts(codes=frozenset({"DH6-101"}))
    card = whatsapp.reply_buttons("#1 DH6-101 · PKR 3 crore", [("photos:DH6-101", "Photos")])
    shown = {"type": "manzil_shown", "search_run_id": "x", "items": []}
    out = turn_engine.ground_customer([card, shown], facts, st.cache.get(), "roman_urdu")
    assert [pl["interactive"]["body"]["text"] for pl in out] == [
        "Ye maloomat mere paas nahi — agent confirm kar denge."]  # and SHOWN dropped


GENERIC_ENTRY = "Hello! Can I get more info on this?"


@pytest.mark.parametrize("remaining", [5, 10, 11])
def test_entry_clarification_and_browse_use_only_public_inventory(st, remaining):
    st.engine.entry_clarification = True
    codes = [row[0] for row in st.query(
        "SELECT listing_code FROM v_public_listing ORDER BY listing_code")]
    assert len(codes) >= remaining
    st.query(
        "UPDATE property SET status = 'on_hold' WHERE listing_code = ANY(%s) RETURNING id",
        (codes[remaining:],))
    reply, = turn(st, GENERIC_ENTRY)
    assert st.requests == []
    assert whatsapp.summary(reply).startswith("Happy to help! Which property")
    assert "handoff:request" in button_ids(reply)
    assert (customer_tools.SHOW_ALL in button_ids(reply)) is (remaining <= 10)
    assert st.query("SELECT 1 FROM search_run") == []
    st.script.clear()

    # Recheck the cap if someone taps a previously issued button.
    results = tap(st, customer_tools.SHOW_ALL)
    assert st.requests == []
    if remaining > 10:
        assert button_ids(results[0]) == ["handoff:request"]
        assert st.query("SELECT 1 FROM search_run") == []
        return
    assert latest_shown(st) == codes[:remaining]
    assert st.query("SELECT requirement_version, total_matches FROM search_run") == [
        (1, remaining)]
    assert st.query("SELECT slots FROM requirement_state") == [({},)]
    assert st.query("SELECT ops -> 0 ->> 'status' FROM requirement_patch_log") == [("noop",)]


def test_entry_clarification_leaves_a_previously_shown_listing_detail_unchanged(st):
    st.engine.entry_clarification = True
    turn(st, "Show me DH6-101")
    assert st.requests == []
    st.script.clear()
    result = turn(st, GENERIC_ENTRY, ("get_property", {"description": "DH6-101"}))
    assert st.requests
    assert all(customer_tools.SHOW_ALL not in button_ids(p) for p in result)



def test_reply_to_entry_clarification_uses_normal_search(st):
    st.engine.entry_clarification = True
    turn(st, GENERIC_ENTRY)
    assert st.requests == []
    st.script.clear()
    result = scenario_2(st)
    assert st.requests and latest_shown(st)
    assert "DH6-101" in sent_text(result)



@pytest.mark.parametrize("source_type", ["post", "ad"])
def test_facebook_entry_uses_clarification_despite_older_listings(st, source_type):
    st.engine.entry_clarification = True
    scenario_2(st)
    before_state = st.state()
    before_shown = latest_shown(st)
    before_requests = len(st.requests)
    before_sent = len(st.client.sent)
    codes = [row[0] for row in st.query(
        "SELECT listing_code FROM v_public_listing ORDER BY listing_code")]
    st.query("UPDATE property SET status='on_hold' WHERE listing_code=ANY(%s) RETURNING id",
             (codes[5:],))
    message = text(GENERIC_ENTRY, sender=CUSTOMER_B)
    message["referral"] = {"source_type": source_type, "source_id": "synthetic-post",
                           "body": "CAPTION_MARKER Sector 14A PKR 3 million"}
    st.deliver(message)
    st.drain()
    [reply] = [payload for _, payload in st.client.sent[before_sent:]]
    assert button_ids(reply) == [customer_tools.SHOW_ALL, "handoff:request"]
    assert "CAPTION_MARKER" not in whatsapp.summary(reply)
    assert len(st.requests) == before_requests
    assert st.state() == before_state
    assert latest_shown(st) == before_shown
