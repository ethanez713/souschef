"""Pantry changes an AI proposed: reading its reply, and what accepting, skipping and undoing do."""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import ing

from souschef.core.inventory import get_or_create_item, pantry_view, set_level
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
from souschef.core.suggestions import latest_waiting, read, save_suggestions
from souschef.models import CanonicalIngredient, InventoryEvent, PantrySuggestion, User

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
    return {row.food: row.id for row in latest_waiting(session, user.id)}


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
            ("eggs", "have"), ("milk", "have"), ("butter", "gone"),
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
    rows = save_suggestions(session, user.id, "Claude", [Change(flour.name, "have", 2)])
    assert "Add a unit" in read(session, rows)[0].question
