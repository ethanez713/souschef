"""Planning meals."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    ing,
    needed,
    pasta_recipe,
    plan_recipe,
    sheet,
    undo_action,
    undo_form,
)

from souschef.core.inventory import record_event
from souschef.core.recipes import save_imported_recipe
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    EventReason,
    MealPlanEntry,
    MealSlot,
    RecipeSource,
    ShoppingListItem,
    User,
)
from souschef.web.common import PAST_DAYS, PLAN_DAYS


def test_plan_page_offers_a_recipe_picker_per_day(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Chip Meal",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/chips",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    page = signed_in.get("/plan")
    assert page.status_code == 200
    assert 'name="plan_date"' in page.text
    assert "Chip Meal" in page.text
    assert 'type="date"' not in page.text


def test_planned_meals_offer_a_cook_button(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Plan Then Cook",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/plan-then-cook",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": date.today().isoformat()},
    )

    page = signed_in.get("/plan")
    assert f"/recipes/{recipe.id}/cook?entry=" in page.text


def test_the_same_meal_is_not_planned_twice_in_one_day(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Once",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/once",
        ),
        source=RecipeSource.URL,
    )
    record_event(
        seeded_session,
        web_user.id,
        ing(seeded_session, "spaghetti"),
        reason=EventReason.MANUAL,
        level=0,
    )
    seeded_session.commit()
    payload = {"recipe_id": recipe.id, "servings": 2, "plan_date": date.today().isoformat()}
    first = signed_in.post("/plan/add", data=payload)
    assert first.headers["location"].startswith("/plan?added=")
    added = signed_in.get(first.headers["location"]).text
    when = date.today().strftime("%a %-d %b")
    assert f"Added Once to {when}" in added
    assert undo_action(added).startswith("/plan/")

    again = signed_in.post("/plan/add", data=payload)
    assert again.headers["location"] == "/plan?skipped=1"
    assert "wasn't added again" in signed_in.get("/plan?skipped=1").text

    seeded_session.expire_all()
    planned = seeded_session.scalars(
        select(MealPlanEntry).where(MealPlanEntry.recipe_id == recipe.id)
    ).all()
    assert len(planned) == 1
    bought = seeded_session.scalars(select(ShoppingListItem)).all()
    assert len(bought) == 1
    assert bought[0].needed_qty < 600


def test_a_night_off_shows_on_the_plan_and_adds_nothing_to_the_list(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    day = date.today().isoformat()
    posted = signed_in.post("/plan/day", data={"plan_date": day, "choice": "n:Eating out"})
    assert posted.headers["location"].startswith("/plan?added=")
    signed_in.post("/plan/day", data={"plan_date": day, "choice": "n:Eating out"})

    page = signed_in.get("/plan")
    assert page.text.count("<strong>Eating out</strong>") == 1
    seeded_session.expire_all()
    assert seeded_session.scalars(select(ShoppingListItem)).all() == []


def test_an_unlisted_night_off_title_is_ignored(signed_in: TestClient) -> None:
    day = date.today().isoformat()
    signed_in.post("/plan/day", data={"plan_date": day, "choice": "n:<b>x</b>"})
    assert "<b>x</b>" not in signed_in.get("/plan").text


def test_the_plan_lists_every_day_with_a_picker_and_plans_a_recipe_once(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Day Pick",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/day-pick",
        ),
        source=RecipeSource.URL,
    )
    record_event(
        seeded_session,
        web_user.id,
        ing(seeded_session, "spaghetti"),
        reason=EventReason.MANUAL,
        level=0,
    )
    seeded_session.commit()
    day = date.today().isoformat()
    page = signed_in.get("/plan")
    for offset in range(PLAN_DAYS):
        listed = date.today() + timedelta(days=offset)
        assert f'aria-label="Add to {listed:%A %-d %B}"' in page.text
    assert f'name="choice" value="r:{recipe.id}"' in page.text
    assert "<select" not in page.text

    for _ in range(2):
        signed_in.post("/plan/day", data={"plan_date": day, "choice": f"r:{recipe.id}"})
    seeded_session.expire_all()
    assert len(seeded_session.scalars(select(MealPlanEntry)).all()) == 1
    assert len(seeded_session.scalars(select(ShoppingListItem)).all()) == 1


def test_an_upcoming_day_sheet_lists_meals_without_a_select(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(
        seeded_session, web_user, "Sheet Meal", "https://example.com/sheet-meal"
    )
    yesterday = date.today() - timedelta(days=1)
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=yesterday,
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=2,
        )
    )
    seeded_session.commit()

    page = signed_in.get("/plan").text
    upcoming = sheet(page, f"day-{date.today().isoformat()}")
    assert "<select" not in upcoming
    assert upcoming.count('name="choice"') == 3
    assert 'value="n:Eating out"' in upcoming
    assert 'value="n:Leftovers"' in upcoming
    assert f'value="r:{recipe.id}"' in upcoming
    assert "Missing 1–3" in upcoming

    past = sheet(page, f"day-{yesterday.isoformat()}")
    assert "<select" not in past
    assert 'name="choice"' not in past
    assert "Sheet Meal" in past


def test_adding_from_the_day_sheet_can_be_undone(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(
        seeded_session, web_user, "Undo Meal", "https://example.com/undo-meal"
    )
    day = date.today()
    posted = signed_in.post(
        "/plan/day", data={"plan_date": day.isoformat(), "choice": f"r:{recipe.id}"}
    )
    page = signed_in.get(posted.headers["location"]).text
    assert f"Added {recipe.title} to {day.strftime('%a %-d %b')}" in page

    seeded_session.expire_all()
    entry = seeded_session.scalar(select(MealPlanEntry))
    assert entry is not None
    assert undo_action(page) == f"/plan/{entry.id}/remove"
    assert seeded_session.scalars(select(ShoppingListItem)).all() != []

    signed_in.post(f"/plan/{entry.id}/remove")
    seeded_session.expire_all()
    assert seeded_session.scalars(select(MealPlanEntry)).all() == []
    assert seeded_session.scalars(select(ShoppingListItem)).all() == []


def test_removing_a_meal_can_be_undone(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(
        seeded_session, web_user, "Restore Meal", "https://example.com/restore-meal"
    )
    day = date.today() + timedelta(days=1)
    entry = MealPlanEntry(
        user_id=web_user.id,
        plan_date=day,
        slot=MealSlot.LUNCH,
        recipe_id=recipe.id,
        servings=6,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    removed = signed_in.post(f"/plan/{entry.id}/remove")
    query = parse_qs(urlparse(removed.headers["location"]).query)
    assert query["recipe"] == [str(recipe.id)]
    assert query["date"] == [day.isoformat()]
    assert query["servings"] == ["6"]
    assert query["slot"] == ["lunch"]
    assert "title" not in query
    page = signed_in.get(removed.headers["location"]).text
    assert f"Removed {recipe.title}" in page

    signed_in.post(undo_action(page))
    seeded_session.expire_all()
    restored = seeded_session.scalars(select(MealPlanEntry)).all()
    assert len(restored) == 1
    assert restored[0].recipe_id == recipe.id
    assert restored[0].plan_date == day
    assert restored[0].servings == 6
    assert restored[0].slot == MealSlot.LUNCH
    assert seeded_session.scalars(select(ShoppingListItem)).all() != []


def test_removing_a_night_off_can_be_undone(
    signed_in: TestClient, seeded_session: Session
) -> None:
    day = date.today()
    posted = signed_in.post(
        "/plan/day", data={"plan_date": day.isoformat(), "choice": "n:Eating out"}
    )
    removed = signed_in.post(undo_action(signed_in.get(posted.headers["location"]).text))
    gone = signed_in.get(removed.headers["location"]).text
    assert "Removed Eating out" in gone
    assert "<strong>Eating out</strong>" not in gone

    signed_in.post(undo_action(gone))
    seeded_session.expire_all()
    restored = seeded_session.scalars(select(MealPlanEntry)).all()
    assert len(restored) == 1
    assert restored[0].freeform_title == "Eating out"
    assert restored[0].plan_date == day
    assert restored[0].servings == 4
    assert restored[0].slot == MealSlot.DINNER


def test_a_freeform_undo_title_is_capped_and_escaped(
    signed_in: TestClient, seeded_session: Session
) -> None:
    raw = "<b>" + ("n" * 250)
    day = date.today()
    page = signed_in.get(
        "/plan",
        params={"title": raw, "date": day.isoformat(), "servings": "4", "slot": "dinner"},
    ).text
    assert "<b>" not in page
    assert "Removed &lt;b&gt;" in page
    assert "n" * 198 not in page
    assert "n" * 197 in page

    signed_in.post(undo_action(page))
    seeded_session.expire_all()
    entry = seeded_session.scalar(select(MealPlanEntry))
    assert entry is not None
    assert entry.freeform_title == raw[:200]
    assert len(entry.freeform_title) == 200


def test_plan_restore_rejects_a_bad_undo(
    signed_in: TestClient, seeded_session: Session
) -> None:
    day = date.today().isoformat()
    quiet = signed_in.get(
        "/plan",
        params={"title": "Eating out", "date": day, "servings": "4", "slot": "brunch"},
    )
    assert 'class="toast"' not in quiet.text
    rejected = signed_in.post(
        "/plan/restore",
        params={"title": "Eating out", "date": day, "servings": "99", "slot": "dinner"},
    )
    assert rejected.status_code == 303
    assert rejected.headers["location"] == "/plan"
    seeded_session.expire_all()
    assert seeded_session.scalars(select(MealPlanEntry)).all() == []


def test_plan_undo_does_not_reveal_another_users_recipe(
    signed_in: TestClient, seeded_session: Session
) -> None:
    other = User(username="someone-else", display_name="x", password_hash="x")
    seeded_session.add(other)
    seeded_session.flush()
    recipe = save_imported_recipe(
        seeded_session,
        other.id,
        RawRecipe(
            title="Hidden Stew",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/hidden-stew",
        ),
        source=RecipeSource.URL,
    )
    entry = MealPlanEntry(
        user_id=other.id,
        plan_date=date.today(),
        slot=MealSlot.DINNER,
        recipe_id=recipe.id,
        servings=2,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    hidden = signed_in.get("/plan", params={"added": str(entry.id)})
    assert "Hidden Stew" not in hidden.text
    assert 'class="toast"' not in hidden.text
    listed = signed_in.get(
        "/plan",
        params={
            "recipe": str(recipe.id),
            "date": date.today().isoformat(),
            "servings": "2",
            "slot": "dinner",
        },
    )
    assert "Hidden Stew" not in listed.text
    denied = signed_in.post(
        "/plan/restore",
        params={
            "recipe": str(recipe.id),
            "date": date.today().isoformat(),
            "servings": "2",
            "slot": "dinner",
        },
    )
    assert denied.status_code == 404
    seeded_session.expire_all()
    assert seeded_session.get(MealPlanEntry, entry.id) is not None
    assert (
        seeded_session.scalars(
            select(MealPlanEntry).where(MealPlanEntry.user_id != other.id)
        ).all()
        == []
    )


def test_the_day_sheet_filters_only_after_eight_recipes(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    for number in range(8):
        save_imported_recipe(
            seeded_session,
            web_user.id,
            RawRecipe(
                title=f"Counted Meal {number}",
                ingredients=["1 pound spaghetti"],
                servings=2,
                source_url=f"https://example.com/counted-{number}",
            ),
            source=RecipeSource.URL,
        )
    seeded_session.commit()
    assert 'class="dayadd-filter"' not in signed_in.get("/plan").text

    save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Ninth Meal",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/counted-ninth",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    page = signed_in.get("/plan").text
    assert page.count('class="dayadd-filter"') == PLAN_DAYS
    assert "autofocus" not in page


def test_moving_a_meal_to_another_day_can_be_undone(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(seeded_session, web_user, "Move Meal", "https://example.com/move-meal")
    origin = date.today()
    target = origin + timedelta(days=1)
    entry = MealPlanEntry(
        user_id=web_user.id,
        plan_date=origin,
        slot=MealSlot.LUNCH,
        recipe_id=recipe.id,
        servings=6,
    )
    note = MealPlanEntry(
        user_id=web_user.id,
        plan_date=target,
        slot=MealSlot.DINNER,
        freeform_title="Eating out",
    )
    seeded_session.add_all([entry, note])
    seeded_session.commit()
    seeded_session.refresh(entry)
    stamped = entry.updated_at

    moved = signed_in.post(f"/plan/{entry.id}/move", data={"plan_date": target.isoformat()})
    assert moved.status_code == 303
    assert moved.headers["location"] == f"/plan?moved={entry.id}&from={origin.isoformat()}"
    seeded_session.expire_all()
    seeded_session.refresh(entry)
    assert entry.plan_date == target
    assert entry.servings == 6
    assert entry.slot == MealSlot.LUNCH
    assert entry.updated_at == stamped
    assert seeded_session.scalars(select(ShoppingListItem)).all() != []

    page = signed_in.get(moved.headers["location"]).text
    when = target.strftime("%a %-d %b")
    assert f"Moved {recipe.title} to {when}" in page
    action, fields = undo_form(page)
    assert action == f"/plan/{entry.id}/move"
    assert fields == {"plan_date": origin.isoformat()}

    undone = signed_in.post(action, data=fields)
    assert undone.status_code == 303
    seeded_session.expire_all()
    seeded_session.refresh(entry)
    assert entry.plan_date == origin
    assert entry.servings == 6
    assert entry.slot == MealSlot.LUNCH

    note_move = signed_in.post(f"/plan/{note.id}/move", data={"plan_date": origin.isoformat()})
    assert "title=" not in note_move.headers["location"]
    note_page = signed_in.get(note_move.headers["location"]).text
    assert f"Moved Eating out to {origin.strftime('%a %-d %b')}" in note_page
    seeded_session.expire_all()
    seeded_session.refresh(note)
    assert note.plan_date == origin
    assert note.freeform_title == "Eating out"


def test_moving_onto_a_day_that_already_has_that_meal_is_blocked(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(
        seeded_session, web_user, "Blocked Meal", "https://example.com/blocked-meal"
    )
    today = date.today()
    other = today + timedelta(days=2)
    first = MealPlanEntry(
        user_id=web_user.id, plan_date=today, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2,
    )
    second = MealPlanEntry(
        user_id=web_user.id, plan_date=other, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2,
    )
    eating = MealPlanEntry(
        user_id=web_user.id, plan_date=today, slot=MealSlot.DINNER, freeform_title="Eating out",
    )
    again = MealPlanEntry(
        user_id=web_user.id, plan_date=other, slot=MealSlot.DINNER, freeform_title="Eating out",
    )
    seeded_session.add_all([first, second, eating, again])
    seeded_session.commit()

    blocked = signed_in.post(f"/plan/{first.id}/move", data={"plan_date": other.isoformat()})
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/plan?blocked=1"
    page = signed_in.get(blocked.headers["location"]).text
    assert "That meal is already on that day, so it stayed where it was." in page
    assert 'class="toast"' not in page
    seeded_session.expire_all()
    seeded_session.refresh(first)
    assert first.plan_date == today

    note_blocked = signed_in.post(
        f"/plan/{eating.id}/move", data={"plan_date": other.isoformat()}
    )
    assert note_blocked.headers["location"] == "/plan?blocked=1"
    seeded_session.expire_all()
    seeded_session.refresh(eating)
    assert eating.plan_date == today


def test_a_cooked_or_skipped_meal_cannot_be_moved(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(seeded_session, web_user, "Closed Meal", "https://example.com/closed-meal")
    today = date.today()
    cooked = MealPlanEntry(
        user_id=web_user.id, plan_date=today, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2, cooked_at=datetime.now(UTC),
    )
    skipped = MealPlanEntry(
        user_id=web_user.id, plan_date=today + timedelta(days=1), slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2, skipped_at=datetime.now(UTC),
    )
    seeded_session.add_all([cooked, skipped])
    seeded_session.commit()
    target = (today + timedelta(days=3)).isoformat()

    assert signed_in.post(f"/plan/{cooked.id}/move", data={"plan_date": target}).status_code == 404
    assert signed_in.post(f"/plan/{skipped.id}/move", data={"plan_date": target}).status_code == 404
    seeded_session.expire_all()
    seeded_session.refresh(cooked)
    seeded_session.refresh(skipped)
    assert cooked.plan_date == today
    assert skipped.plan_date == today + timedelta(days=1)


def test_a_move_outside_the_shown_window_leaves_the_meal(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(seeded_session, web_user, "Window Meal", "https://example.com/window-meal")
    today = date.today()
    home = today + timedelta(days=1)
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=home, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=4,
    )
    seeded_session.add(entry)
    seeded_session.commit()
    past_start = today - timedelta(days=PAST_DAYS)
    week_end = today + timedelta(days=PLAN_DAYS - 1)

    kept = signed_in.post(f"/plan/{entry.id}/move", data={"plan_date": week_end.isoformat()})
    assert kept.headers["location"] == f"/plan?moved={entry.id}&from={home.isoformat()}"
    back = signed_in.post(f"/plan/{entry.id}/move", data={"plan_date": past_start.isoformat()})
    assert back.headers["location"] == f"/plan?moved={entry.id}&from={week_end.isoformat()}"
    seeded_session.expire_all()
    seeded_session.refresh(entry)
    assert entry.plan_date == past_start

    for day in (past_start - timedelta(days=1), week_end + timedelta(days=1), past_start):
        response = signed_in.post(
            f"/plan/{entry.id}/move", data={"plan_date": day.isoformat()}
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/plan"
    seeded_session.expire_all()
    seeded_session.refresh(entry)
    assert entry.plan_date == past_start
    assert entry.servings == 4


def test_the_plan_page_offers_a_move_handle_only_for_an_open_meal(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(seeded_session, web_user, "Handle Meal", "https://example.com/handle-meal")
    today = date.today()
    yesterday = today - timedelta(days=1)
    open_entry = MealPlanEntry(
        user_id=web_user.id, plan_date=today, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2,
    )
    cooked = MealPlanEntry(
        user_id=web_user.id, plan_date=today + timedelta(days=1), slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2, cooked_at=datetime.now(UTC),
    )
    past = MealPlanEntry(
        user_id=web_user.id, plan_date=yesterday, slot=MealSlot.DINNER,
        freeform_title="Eating out",
    )
    seeded_session.add_all([open_entry, cooked, past])
    seeded_session.commit()

    page = signed_in.get("/plan").text
    assert f'data-move="{open_entry.id}"' in page
    assert f'data-move="{past.id}"' in page
    assert f'data-move="{cooked.id}"' not in page
    assert f'aria-label="Move {recipe.title}"' in page
    assert 'aria-label="Move Eating out"' in page
    assert page.count("data-drop") == PLAN_DAYS
    assert "plan.js" in page
    yesterday_row = re.search(
        rf'<div class="list-row plan-day" id="d-{yesterday.isoformat()}"[^>]*>', page
    )
    today_row = re.search(
        rf'<div class="list-row plan-day today" id="d-{today.isoformat()}"[^>]*>', page
    )
    assert yesterday_row is not None and "data-drop" not in yesterday_row.group(0)
    assert today_row is not None and "data-drop" in today_row.group(0)
    assert 'class="plan-spacer"' in page


def test_a_move_toast_ignores_a_bad_or_foreign_entry(
    signed_in: TestClient, seeded_session: Session
) -> None:
    other = User(username="someone-else", display_name="x", password_hash="x")
    seeded_session.add(other)
    seeded_session.flush()
    recipe = save_imported_recipe(
        seeded_session,
        other.id,
        RawRecipe(
            title="Hidden Move",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/hidden-move",
        ),
        source=RecipeSource.URL,
    )
    entry = MealPlanEntry(
        user_id=other.id, plan_date=date.today(), slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=2,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    hidden = signed_in.get(
        "/plan", params={"moved": str(entry.id), "from": date.today().isoformat()}
    )
    assert "Hidden Move" not in hidden.text
    assert 'class="toast"' not in hidden.text
    garbled = signed_in.get("/plan", params={"moved": "nope", "from": "yesterday"})
    assert 'class="toast"' not in garbled.text
    denied = signed_in.post(
        f"/plan/{entry.id}/move",
        data={"plan_date": (date.today() + timedelta(days=1)).isoformat()},
    )
    assert denied.status_code == 404
    seeded_session.expire_all()
    assert seeded_session.get(MealPlanEntry, entry.id).plan_date == date.today()


def test_a_recipe_that_is_not_yours_cannot_be_planned_by_day(
    signed_in: TestClient, seeded_session: Session
) -> None:
    other = User(username="someone-else", display_name="x", password_hash="x")
    seeded_session.add(other)
    seeded_session.flush()
    recipe = save_imported_recipe(
        seeded_session,
        other.id,
        RawRecipe(
            title="Theirs",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/theirs",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    posted = signed_in.post(
        "/plan/day", data={"plan_date": date.today().isoformat(), "choice": f"r:{recipe.id}"}
    )
    assert posted.status_code == 404


def test_a_planned_recipe_is_marked_with_its_day_in_add_a_meal(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Marked Meal",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/marked-meal",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    today = date.today()
    signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": today.isoformat()},
    )

    assert f"planned {today.strftime('%a')}" in signed_in.get("/plan").text


def test_editing_a_planned_meals_servings_rescales_the_list_and_is_remembered(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.MANUAL, level=0)
    day = date.today() + timedelta(days=1)
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=day, slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=4,
    )
    seeded_session.add(entry)
    seeded_session.commit()
    signed_in.get("/shopping")
    assert needed(seeded_session, web_user, pasta) == 400

    changed = signed_in.post(f"/plan/{entry.id}/servings", data={"servings": "2"})
    assert changed.status_code == 303
    assert needed(seeded_session, web_user, pasta) == 200
    seeded_session.refresh(recipe)
    assert recipe.last_servings == 2

    other_day = day + timedelta(days=1)
    signed_in.post(
        "/plan/day", data={"plan_date": other_day.isoformat(), "choice": f"r:{recipe.id}"}
    )
    seeded_session.expire_all()
    added = seeded_session.scalar(
        select(MealPlanEntry).where(
            MealPlanEntry.recipe_id == recipe.id, MealPlanEntry.plan_date == other_day
        )
    )
    assert added.servings == 2


def test_the_plan_row_has_a_servings_field(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=date.today() + timedelta(days=1),
        slot=MealSlot.DINNER, recipe_id=recipe.id, servings=6,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    page = signed_in.get("/plan").text
    assert f'action="/plan/{entry.id}/servings"' in page
    stepper = page.split(f'id="serv-{entry.id}"', 1)[1].split("</form>", 1)[0]
    assert '<span class="num">6</span>' in stepper
    assert 'name="servings" value="5"' in stepper
    assert 'name="servings" value="7"' in stepper


def test_servings_must_be_between_one_and_fifty(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=date.today() + timedelta(days=1),
        slot=MealSlot.DINNER, recipe_id=recipe.id, servings=4,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    for bad in ("0", "-1", "51", "x"):
        response = signed_in.post(f"/plan/{entry.id}/servings", data={"servings": bad})
        assert response.status_code in (400, 422), bad
    seeded_session.refresh(entry)
    assert entry.servings == 4


def test_another_users_plan_entry_servings_cannot_be_edited(
    signed_in: TestClient, seeded_session: Session
) -> None:
    other = User(username="someone-else", display_name="x", password_hash="x")
    seeded_session.add(other)
    seeded_session.flush()
    recipe = pasta_recipe(seeded_session, other)
    entry = MealPlanEntry(
        user_id=other.id, plan_date=date.today() + timedelta(days=1),
        slot=MealSlot.DINNER, recipe_id=recipe.id, servings=4,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    assert signed_in.post(f"/plan/{entry.id}/servings", data={"servings": "2"}).status_code == 404
    seeded_session.refresh(entry)
    assert entry.servings == 4


def _planned(session: Session, user: User, day: date) -> MealPlanEntry:
    recipe = pasta_recipe(session, user)
    entry = MealPlanEntry(
        user_id=user.id, plan_date=day, slot=MealSlot.DINNER, recipe_id=recipe.id, servings=2
    )
    session.add(entry)
    session.commit()
    return entry


def test_a_night_takes_a_note_in_your_own_words(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    day = (date.today() + timedelta(days=2)).isoformat()
    added = signed_in.post(
        "/plan/day",
        data={"plan_date": day, "note": "  tacos or something  "},
        follow_redirects=False,
    )
    entry = seeded_session.scalar(select(MealPlanEntry))
    assert entry is not None and entry.freeform_title == "tacos or something"
    assert "Added tacos or something" in signed_in.get(added.headers["location"]).text
    assert "tacos or something" in sheet(signed_in.get("/plan").text, f"day-{day}")

    signed_in.post("/plan/day", data={"plan_date": day, "note": "   "})
    assert len(seeded_session.scalars(select(MealPlanEntry)).all()) == 1


def test_a_skipped_meal_says_so_and_can_be_put_back(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    entry = _planned(seeded_session, web_user, date.today())

    skipped = signed_in.post(f"/plan/{entry.id}/skip", data={"next": "/plan"})
    page = signed_in.get(skipped.headers["location"]).text
    assert "Skipped Pasta Night" in page
    assert undo_action(page) == f"/plan/{entry.id}/unskip"
    assert '<span class="plan-slot-state">Skipped</span>' in page

    signed_in.post(f"/plan/{entry.id}/unskip")
    seeded_session.expire_all()
    assert seeded_session.get(MealPlanEntry, entry.id).skipped_at is None
    assert "plan-slot-state" not in signed_in.get("/plan").text


def test_a_meal_logged_late_by_mistake_can_be_taken_back_later(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    day = date.today() - timedelta(days=3)
    entry = _planned(seeded_session, web_user, day)
    signed_in.post(
        f"/recipes/{entry.recipe_id}/cooked",
        data={"entry_id": entry.id, "servings": 2, "cooked_on": day.isoformat()},
    )

    in_sheet = sheet(signed_in.get("/plan").text, f"day-{day.isoformat()}")
    assert "Not cooked after all" in in_sheet
    recipe_page = signed_in.get(f"/recipes/{entry.recipe_id}").text
    assert f"Cooked {day.strftime('%a %-d %b')}" in recipe_page

    undo = re.search(r'action="(/recipes/\d+/cooks/\d+/undo)"', in_sheet)
    assert undo is not None
    signed_in.post(undo.group(1), data={"next": "/plan"})
    seeded_session.expire_all()
    assert seeded_session.get(MealPlanEntry, entry.id).cooked_at is None


def test_home_opens_the_plan_on_tonight(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    today = date.today().isoformat()
    page = signed_in.get(f"/plan?day={today}").text
    assert f'document.getElementById("day-{today}").showModal()' in page
    assert ".showModal()</script>" not in signed_in.get("/plan").text
    assert signed_in.get("/plan?day=nonsense").status_code == 200
