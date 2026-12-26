"""Pantry changes an AI proposed: reading its reply, and what accepting, skipping and undoing do."""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import ing

from souschef.core.inventory import get_or_create_item, pantry_view, set_level, usual_pack
from souschef.core.suggestion_format import (
    CHANGES_SCHEMA,
    EXAMPLE_SOURCE,
    MOST_CHANGES,
    Change,
    FormatError,
    parse_changes,
    parse_paste,
    paste_instructions,
)
from souschef.core.suggestions import (
    Reading,
    accept,
    read_as_typed,
    read_waiting,
    save_suggestions,
    undo,
)
from souschef.models import CanonicalIngredient, InventoryEvent, PantrySuggestion, User
from souschef.planning.shopping import live_list

PAGE = "/pantry/suggestions"


def _reply(*changes: dict, source: str = "Claude") -> str:
    block = json.dumps({"source": source, "changes": list(changes)})
    return f"Here is what I can see {{roughly}}:\n```json\n{block}\n```\nAnything else?"


@pytest.fixture
def user(user: User, session: Session) -> User:
    """Committed, so the app finds this account instead of making its own."""
    session.commit()
    return user


@pytest.fixture
def client(user: User, client: TestClient) -> TestClient:
    client.follow_redirects = True
    return client


def _paste(client: TestClient, *changes: dict, source: str = "Claude") -> str:
    answer = client.post(f"{PAGE}/paste", data={"text": _reply(*changes, source=source)})
    assert answer.status_code == 200, answer.text
    return answer.text


def _levels(session: Session, user: User) -> dict[str, float]:
    session.expire_all()
    views = pantry_view(session, user.id, include_empty=True)
    return {view.ingredient.name: view.quantity for view in views if view.is_known}


def _waiting(session: Session, user: User) -> dict[str, int]:
    session.expire_all()
    rows = [reading.suggestion for reading in read_waiting(session, user.id)]
    return {row.food: row.id for row in rows}


def _shown_ids(page: str, action: str) -> str:
    form = page[page.index(f'action="{PAGE}/{action}"') :]
    found = re.search(r'name="ids" value="([\d,]*)"', form)
    assert found
    return found[1]


def _undo(client: TestClient, page: str) -> None:
    client.post(f"{PAGE}/undo", data={"ids": _shown_ids(page, "undo")})


class TestFormat:
    def test_the_instructions_show_a_reply_the_app_can_read(self) -> None:
        question = paste_instructions(["eggs"])
        _source, changes = parse_paste(question.replace(EXAMPLE_SOURCE, "Claude"))
        assert [(change.food, change.status) for change in changes] == [
            ("eggs", "have"), ("milk", "have"), ("butter", "gone"), ("rice", "bought"),
        ]

    def test_a_reply_that_was_cut_short_says_so(self) -> None:
        with pytest.raises(FormatError, match="cut short"):
            parse_paste(_reply({"food": "leeks", "status": "have"})[:-40])

    def test_the_question_pasted_back_is_not_an_answer(self) -> None:
        with pytest.raises(FormatError, match="the question for the AI"):
            parse_paste(paste_instructions(["eggs"]))

    def test_a_whole_chat_yields_the_reply_and_not_the_example(self) -> None:
        chat = paste_instructions(["eggs"]) + "\n\n" + _reply({"food": "leeks", "status": "have"})
        assert [change.food for change in parse_paste(chat)[1]] == ["leeks"]

    def test_text_is_reduced_to_one_plain_line(self) -> None:
        raw = {"food": " green\n\tonions\x00\u202e ", "status": "have"}
        assert parse_changes([raw])[0].food == "green onions"

    def test_none_left_said_as_zero_is_gone(self) -> None:
        change = parse_changes([{"food": "milk", "status": "have", "amount": 0}])[0]
        assert (change.status, change.amount) == ("gone", None)

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            [],
            {},
            ["eggs"],
            [{"status": "have"}],
            [{"food": "  ", "status": "have"}],
            [{"food": "eggs"}],
            [{"food": "eggs", "status": "deleted"}],
            [{"food": "eggs", "status": "bought", "amount": 0}],
            [{"food": "eggs", "status": "have", "amount": "6"}],
            [{"food": "eggs", "status": "have", "amount": True}],
            [{"food": "eggs", "status": "have", "amount": -1}],
            [{"food": "eggs", "status": "have", "amount": float("nan")}],
            [{"food": "eggs", "status": "have", "amount": float("inf")}],
            [{"food": "eggs", "status": "have", "amount": 10**400}],
            [{"food": "eggs", "status": "have", "place": "../etc"}],
            [{"food": "x" * 81, "status": "have"}],
            [{"food": "eggs", "status": "have", "note": "x" * 201}],
            [{"food": "eggs", "status": "have"}] * (MOST_CHANGES + 1),
        ],
    )
    def test_anything_else_is_refused_in_words(self, raw: object) -> None:
        with pytest.raises(FormatError):
            parse_changes(raw)

    @pytest.mark.parametrize("text", ["", "no", "{" * 5000, '{"a": 1}', "[" * 50_000, "x" * 70_000])
    def test_a_paste_with_no_changes_in_it_is_refused(self, text: str) -> None:
        with pytest.raises(FormatError):
            parse_paste(text)

    def test_the_schema_names_every_field_a_change_has(self) -> None:
        assert set(CHANGES_SCHEMA["items"]["properties"]) == set(Change.__dataclass_fields__)


class TestReview:
    def test_a_paste_waits_and_changes_nothing(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        before = _levels(session, user)
        page = _paste(client, {"food": "eggs", "status": "have", "amount": 6})
        assert "Claude suggested changes" in page
        assert _levels(session, user) == before
        assert session.scalars(select(InventoryEvent)).all() == []
        for path in ("/", "/pantry"):
            assert "Claude suggested changes" in client.get(path).text

    def test_accepting_sets_the_level_as_a_guess(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        set_level(session, user.id, ing(session, "eggs"), 12)
        session.commit()
        _paste(client, {"food": "eggs", "status": "have", "amount": 6, "note": "half a box"})
        page = client.post(f"{PAGE}/accept", data={"ids": _waiting(session, user)["eggs"]}).text
        assert "Updated eggs" in page
        assert _levels(session, user)["eggs"] == 6
        item = get_or_create_item(session, user.id, ing(session, "eggs"))
        assert item.low < 6 < item.high
        event = session.scalars(select(InventoryEvent).order_by(InventoryEvent.id.desc())).first()
        assert event is not None and event.source_ref.startswith("suggestion:")

        _undo(client, page)
        assert _levels(session, user)["eggs"] == 12
        assert "eggs" in _waiting(session, user)

    def test_accept_all_leaves_what_needs_an_answer(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        set_level(session, user.id, ing(session, "butter"), 200)
        session.commit()
        page = _paste(
            client,
            {"food": "eggs", "status": "have", "amount": 6, "unit": "count"},
            {"food": "butter", "status": "gone"},
            {"food": "dragonfruit jam", "status": "have", "amount": 1, "unit": "jar"},
            {"food": "sriracha mayo", "status": "have"},
            {"food": "yuzu juice", "status": "have", "amount": 2, "unit": "cups",
             "place": "fridge"},
        )
        done = client.post(f"{PAGE}/accept", data={"ids": _shown_ids(page, "accept")}).text
        assert "Updated 3 foods" in done
        levels = _levels(session, user)
        assert (levels["eggs"], levels["butter"]) == (6, 0)
        assert levels["yuzu juice"] == pytest.approx(473, abs=1)
        assert get_or_create_item(session, user.id, ing(session, "yuzu juice")).location == "fridge"
        assert set(_waiting(session, user)) == {"dragonfruit jam", "sriracha mayo"}

        _undo(client, done)
        assert _levels(session, user)["butter"] == 200
        assert len(_waiting(session, user)) == 5

    def test_accept_all_takes_only_what_the_page_showed(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        page = _paste(client, {"food": "eggs", "status": "have", "amount": 6})
        save_suggestions(session, user.id, "Grok", [Change("eggs", "gone"), Change("milk", "gone")])
        session.commit()
        client.post(f"{PAGE}/accept", data={"ids": _shown_ids(page, "accept")})
        assert "eggs" not in _levels(session, user)
        assert set(_waiting(session, user)) == {"eggs", "milk"}

    def test_the_last_word_on_a_food_replaces_the_earlier_one(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        _paste(client, {"food": "eggs", "status": "have", "amount": 6})
        _paste(client, {"food": "Eggs", "status": "have", "amount": 4})
        waiting = _waiting(session, user)
        assert list(waiting) == ["Eggs"]
        client.post(f"{PAGE}/accept", data={"ids": waiting["Eggs"]})
        assert _levels(session, user)["eggs"] == 4
        assert _waiting(session, user) == {}

    def test_a_question_is_answered_in_the_person_s_words(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        _paste(client, {"food": "dragonfruit jam", "status": "have", "amount": 1, "unit": "jar"})
        url = f"{PAGE}/{_waiting(session, user)['dragonfruit jam']}/accept"
        typed = {"food": "dragonfruit jam", "quantity": "1", "unit": "jar"}
        asked = client.post(url, data=typed)
        assert asked.status_code == 400 and "How much is in one jar?" in asked.text
        assert "dragonfruit jam" not in _levels(session, user)
        client.post(url, data=typed | {"quantity": "10", "unit": "oz"})
        assert _levels(session, user)["dragonfruit jam"] == pytest.approx(283.5, abs=1)

    def test_an_unlikely_amount_is_asked_about_first(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        _paste(client, {"food": "eggs", "status": "have", "amount": 600})
        row = _waiting(session, user)["eggs"]
        client.post(f"{PAGE}/accept", data={"ids": row})
        assert "eggs" not in _levels(session, user)
        typed = {"food": "eggs", "quantity": "900", "unit": ""}
        asked = client.post(f"{PAGE}/{row}/accept", data=typed)
        assert "Is it right?" in asked.text and 'value="900"' in asked.text
        assert "eggs" not in _levels(session, user)
        entry = re.findall(r'name="asked" value="([^"]+)"', asked.text)
        client.post(f"{PAGE}/{row}/accept", data=typed | {"asked": entry[0]})
        assert _levels(session, user)["eggs"] == 900

    def test_skipping_changes_nothing_and_can_be_undone(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        page = _paste(client, *({"food": food, "status": "gone"} for food in ("eggs", "milk")))
        page = client.post(f"{PAGE}/skip", data={"ids": _shown_ids(page, "skip")}).text
        assert "Skipped 2 foods" in page and _waiting(session, user) == {}
        _undo(client, page)
        assert set(_waiting(session, user)) == {"eggs", "milk"}
        assert _levels(session, user) == {}

    def test_what_an_ai_wrote_is_shown_as_text(self, client: TestClient) -> None:
        attack = "<script>alert(1)</script>"
        page = _paste(client, {"food": attack, "status": "gone", "note": attack}, source="<b>x</b>")
        assert "<script>alert" not in page and "<b>x</b>" not in page
        assert "<b>x</b>" not in client.get("/").text

    def test_a_bad_reply_comes_back_to_fix(self, client: TestClient, session: Session) -> None:
        answer = client.post(f"{PAGE}/paste", data={"text": "I see eggs"})
        assert answer.status_code == 400
        assert "No list of food found" in answer.text and "I see eggs" in answer.text
        assert session.scalars(select(PantrySuggestion)).all() == []

    def test_another_kitchen_s_suggestions_are_out_of_reach(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        other = User(username="other", display_name="Other")
        session.add(other)
        session.flush()
        row = save_suggestions(session, other.id, "Claude", [Change("eggs", "have", 6)])[0]
        session.commit()
        data = {"ids": row.id, "food": "eggs", "quantity": "6"}
        assert client.post(f"{PAGE}/{row.id}/accept", data=data).status_code == 404
        for action in ("accept", "skip", "undo"):
            client.post(f"{PAGE}/{action}", data=data)
        session.expire_all()
        assert row.resolved_at is None


def test_a_mass_needs_its_unit(seeded_session: Session, user: User) -> None:
    session = seeded_session
    flour = session.scalars(
        select(CanonicalIngredient).where(CanonicalIngredient.base_unit == "g")
    ).first()
    assert flour is not None
    save_suggestions(session, user.id, "Claude", [Change(flour.name, "have", 2)])
    assert "Add a unit" in read_waiting(session, user.id)[0].question


class TestSeveralLooks:
    """An AI looks more than once, and names food its own way."""

    @pytest.fixture
    def look(self, seeded_session: Session, user: User):
        def look(*changes: Change) -> dict[str, Reading]:
            save_suggestions(seeded_session, user.id, "Claude", list(changes))
            found = read_waiting(seeded_session, user.id)
            return {reading.ingredient.name: reading for reading in found}

        return look

    def _hold(self, session: Session, user: User, food: str, level: float) -> None:
        set_level(session, user.id, ing(session, food), level)

    def test_two_names_for_one_food_add_up(self, look) -> None:
        found = look(Change("red bell pepper", "have", 1), Change("yellow bell pepper", "have", 2))
        assert [reading.level for reading in found.values()] == [3]
        assert next(iter(found.values())).foods == ["red bell pepper", "yellow bell pepper"]

    def test_one_food_in_two_places_adds_up_and_a_repeat_does_not(self, look) -> None:
        fridge = Change("tomato", "have", 2, place="fridge")
        assert look(fridge, fridge, Change("tomato", "have", 5, place="other"))["tomato"].level == 7

    def test_a_later_look_replaces_an_amount(self, look) -> None:
        look(Change("red bell pepper", "have", 3))
        assert next(iter(look(Change("yellow bell pepper", "have", 1)).values())).level == 1

    def test_a_vaguer_look_keeps_the_amount(self, look, seeded_session, user) -> None:
        self._hold(seeded_session, user, "eggs", 1)
        look(Change("eggs", "have", 11))
        assert look(Change("eggs", "have"))["eggs"].level == 11

    def test_food_that_ran_out_and_came_back_is_not_the_old_amount(
        self, look, seeded_session, user
    ) -> None:
        self._hold(seeded_session, user, "tomato", 7)
        assert look(Change("tomato", "gone"))["tomato"].gone
        tomato = look(Change("tomato", "have"))["tomato"]
        assert tomato.question or tomato.assumed

    def test_the_last_look_wins_when_it_says_gone(self, look) -> None:
        look(Change("eggs", "have", 6))
        assert look(Change("eggs", "gone"))["eggs"].gone

    def test_settling_a_food_settles_every_look_and_undo_brings_all_back(
        self, look, seeded_session, user
    ) -> None:
        look(Change("eggs", "gone"))
        eggs = look(Change("eggs", "have", 6))["eggs"]
        accept(seeded_session, eggs)
        assert read_waiting(seeded_session, user.id) == []
        assert len(undo(seeded_session, user.id, [row.id for row in eggs.rows])) == 1
        assert len(read_waiting(seeded_session, user.id)[0].rows) == 2
        assert read_waiting(seeded_session, user.id)[0].level == 6

    def test_an_answer_is_not_added_to_the_ai_s_count_after_undo(
        self, look, seeded_session, user
    ) -> None:
        pepper = next(iter(
            look(Change("red bell pepper", "have", 1), Change("yellow bell pepper", "have", 1))
            .values()
        ))
        typed = read_as_typed(seeded_session, pepper, food="bell pepper", amount=3, unit=None)
        accept(seeded_session, typed, stated=True)
        undo(seeded_session, user.id, [row.id for row in typed.rows])
        assert [reading.level for reading in read_waiting(seeded_session, user.id)] == [3]


class TestWhatWasBought:
    """A receipt says what came in, not what there is."""

    @pytest.fixture
    def four_eggs(self, session: Session, user: User) -> None:
        set_level(session, user.id, ing(session, "eggs"), 4)
        session.commit()

    def _accept(self, client: TestClient, session: Session, user: User, food: str) -> str:
        return client.post(f"{PAGE}/accept", data={"ids": _waiting(session, user)[food]}).text

    def test_it_is_added_to_what_is_there_and_undo_takes_it_back_out(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        page = _paste(client, {"food": "eggs", "status": "bought", "amount": 12})
        assert "Bought 1 dozen" in page and "you have 4 eggs" in page
        done = self._accept(client, session, user, "eggs")
        assert _levels(session, user)["eggs"] == 16
        assert "was 4 eggs" in done
        _undo(client, done)
        assert _levels(session, user)["eggs"] == 4

    def test_no_amount_is_one_usual_pack_more(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        set_level(session, user.id, ing(session, "penne"), 100)
        session.commit()
        assert "the usual pack" in _paste(client, {"food": "penne", "status": "bought"})
        self._accept(client, session, user, "penne")
        assert _levels(session, user)["penne"] == 100 + usual_pack(ing(session, "penne"))

    def test_the_same_receipt_sent_twice_counts_once(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        receipt = ({"food": "eggs", "status": "bought", "amount": 12},
                   {"food": "tomato", "status": "bought", "amount": 3})
        _paste(client, *receipt)
        _paste(client, *receipt)
        self._accept(client, session, user, "eggs")
        assert _levels(session, user)["eggs"] == 16
        assert set(_waiting(session, user)) == {"tomato"}

    def test_two_different_receipts_ask_for_the_total(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        _paste(client, {"food": "eggs", "status": "bought", "amount": 12})
        page = _paste(client, {"food": "eggs", "status": "bought", "amount": 6})
        assert "How much did you buy in all?" in page
        row = _waiting(session, user)["eggs"]
        client.post(f"{PAGE}/accept", data={"ids": row})
        assert _levels(session, user)["eggs"] == 4
        client.post(f"{PAGE}/{row}/accept", data={"food": "eggs", "quantity": "18"})
        assert _levels(session, user)["eggs"] == 22

    def test_a_receipt_sent_again_after_it_was_accepted_asks_first(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        receipt = {"food": "eggs", "status": "bought", "amount": 12}
        _paste(client, receipt)
        self._accept(client, session, user, "eggs")
        assert "Skip it if that was the same shop." in _paste(client, receipt)
        self._accept(client, session, user, "eggs")
        assert _levels(session, user)["eggs"] == 16
        url = f"{PAGE}/{_waiting(session, user)['eggs']}/accept"
        client.post(url, data={"food": "eggs", "quantity": "12"})
        assert _levels(session, user)["eggs"] == 28

    def test_a_look_at_the_shelf_after_the_receipt_is_the_whole_amount(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        _paste(client, {"food": "eggs", "status": "bought", "amount": 12})
        _paste(client, {"food": "eggs", "status": "have", "amount": 15})
        self._accept(client, session, user, "eggs")
        assert _levels(session, user)["eggs"] == 15

    def test_a_receipt_after_a_look_at_the_shelf_is_on_top_of_it(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        _paste(client, {"food": "eggs", "status": "gone"})
        _paste(client, {"food": "eggs", "status": "bought", "amount": 12})
        self._accept(client, session, user, "eggs")
        assert _levels(session, user)["eggs"] == 12

    def test_a_ticked_shop_line_is_not_bought_a_second_time(
        self, client: TestClient, session: Session, user: User, four_eggs: None
    ) -> None:
        client.post("/shopping/add", data={"name": "eggs", "amount": "12"})
        line = next(row for row in live_list(session, user.id).items if row.label == "eggs")
        line.is_checked = True
        session.commit()
        _paste(client, {"food": "eggs", "status": "bought", "amount": 12})
        done = self._accept(client, session, user, "eggs")
        client.post("/shopping/stock")
        assert _levels(session, user)["eggs"] == 16
        _undo(client, done)
        assert _levels(session, user)["eggs"] == 4
        session.expire_all()
        line = next(row for row in live_list(session, user.id).items if row.label == "eggs")
        assert not line.is_stocked and not line.is_skipped


class TestWhatAFoodIs:
    @pytest.mark.parametrize("label", ["lemon juice", "cut cucumber and red pepper"])
    def test_a_label_is_not_the_food_it_mentions(
        self, seeded_session: Session, user: User, label: str
    ) -> None:
        save_suggestions(seeded_session, user.id, "Claude", [Change(label, "have")])
        reading = read_waiting(seeded_session, user.id)[0]
        assert reading.is_new and reading.ingredient.name == label

    def test_a_known_food_with_no_amount_is_one_usual_pack(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        page = _paste(client, {"food": "penne", "status": "have", "note": "a glass jar"})
        assert "the usual pack" in page and "a glass jar" in page
        done = client.post(f"{PAGE}/accept", data={"ids": _shown_ids(page, "accept")}).text
        assert re.search(r"Updated penne: \d", done)
        assert _levels(session, user)["penne"] > 0

    def test_a_count_of_something_weighed_is_asked_about_in_words(
        self, client: TestClient
    ) -> None:
        page = _paste(client, {"food": "ketchup", "status": "have", "amount": 1, "unit": "count"})
        assert "How much is there?" in page and "convert" not in page

    def test_a_name_kept_as_another_food_says_so(self, client: TestClient) -> None:
        page = _paste(client, {"food": "white beans", "status": "have", "amount": 300, "unit": "g"})
        assert "white beans</span>" in page and "kept as cannellini beans" in page


class TestLookingBack:
    def test_an_accepted_change_can_be_undone_after_the_next_one(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        for food in ("eggs", "tomato"):
            set_level(session, user.id, ing(session, food), 5)
        session.commit()
        _paste(client, *({"food": food, "status": "gone"} for food in ("eggs", "tomato")))
        waiting = _waiting(session, user)
        for food in ("eggs", "tomato"):
            page = client.post(f"{PAGE}/accept", data={"ids": waiting[food]}).text
        assert "Accepted this week" in page and page.count("None, was 5") == 2
        client.post(f"{PAGE}/undo", data={"ids": waiting["eggs"]})
        levels = _levels(session, user)
        assert (levels["eggs"], levels["tomato"]) == (5, 0)
        assert list(_waiting(session, user)) == ["eggs"]

    def test_only_the_last_change_to_a_food_is_listed(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        for amount in (6, 4):
            page = _paste(client, {"food": "eggs", "status": "have", "amount": amount})
            page = client.post(f"{PAGE}/accept", data={"ids": _shown_ids(page, "accept")}).text
        assert "4 eggs, was 6" in page and "6 eggs, was" not in page

    def test_the_person_s_own_amount_is_not_a_guess(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        _paste(client, {"food": "eggs", "status": "have", "amount": 6})
        url = f"{PAGE}/{_waiting(session, user)['eggs']}/accept"
        client.post(url, data={"food": "eggs", "quantity": "8"})
        item = get_or_create_item(session, user.id, ing(session, "eggs"))
        assert item.low == item.quantity == item.high == 8

    def test_seeing_the_same_amount_again_does_not_make_it_less_sure(
        self, client: TestClient, session: Session, user: User
    ) -> None:
        set_level(session, user.id, ing(session, "eggs"), 6)
        session.commit()
        page = _paste(client, {"food": "eggs", "status": "have", "amount": 6})
        assert "Same as you have" in page
        client.post(f"{PAGE}/accept", data={"ids": _shown_ids(page, "accept")})
        item = get_or_create_item(session, user.id, ing(session, "eggs"))
        assert item.low == item.high == 6
