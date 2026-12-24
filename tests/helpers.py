"""Reading pages and seeding a kitchen, shared by the page tests."""

from __future__ import annotations

import re
from datetime import date
from html import unescape
from html.parser import HTMLParser

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.inventory import record_event
from souschef.core.recipes import save_imported_recipe
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    MealSlot,
    PantryItem,
    Recipe,
    RecipeSource,
    ShoppingListItem,
    User,
)


def ing(session: Session, name: str) -> CanonicalIngredient:
    found = session.scalar(select(CanonicalIngredient).where(CanonicalIngredient.name == name))
    assert found is not None
    return found


def shop_item_id(html: str, label: str) -> int:
    marker = re.search(rf">\s*{re.escape(label)}\s*<", html)
    assert marker is not None, label
    window = html[max(0, marker.start() - 1200) : marker.start()]
    found = re.findall(r'action="/shopping/item/(\d+)/check"', window)
    assert found, label
    return int(found[-1])


def plan_pasta(session: Session, user: User, title: str, url: str) -> MealPlanEntry:
    recipe = save_imported_recipe(
        session,
        user.id,
        RawRecipe(title=title, ingredients=["1 pound spaghetti"], servings=1, source_url=url),
        source=RecipeSource.URL,
    )
    entry = MealPlanEntry(
        user_id=user.id,
        plan_date=date.today(),
        slot=MealSlot.DINNER,
        recipe_id=recipe.id,
        servings=1,
    )
    session.add(entry)
    pasta = next(line.ingredient for line in recipe.ingredients if line.ingredient is not None)
    record_event(session, user.id, pasta, reason=EventReason.MANUAL, level=0)
    session.commit()
    return entry


def pantry_row(session: Session, user: User, name: str) -> PantryItem | None:
    session.expire_all()
    ingredient = ing(session, name)
    return session.scalar(
        select(PantryItem).where(
            PantryItem.user_id == user.id,
            PantryItem.ingredient_id == ingredient.id,
        )
    )


def checked_unit(html: str) -> str | None:
    for value, attrs in re.findall(
        r'<input type="radio" name="unit" value="([^"]*)"([^>]*)>', html
    ):
        if "checked" in attrs:
            return value
    return None


def unit_values(html: str) -> list[str]:
    return re.findall(r'<input type="radio" name="unit" value="([^"]*)"', html)


def pantry_add_sheet(client: TestClient, name: str) -> str:
    response = client.post("/pantry/add", data={"name": name, "quantity": "0"})
    assert response.status_code == 400
    return response.text


def shop_add_sheet(client: TestClient, name: str) -> str:
    response = client.post("/shopping/add", data={"name": name, "amount": "0"})
    assert response.status_code == 400
    return response.text


VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "source", "track", "wbr",
})
SHOP_META = re.compile(r"Shopping · \d{1,2} \w{3}–\d{1,2} \w{3} · (\d+) to get")


class RowLeads(HTMLParser):
    """First non-empty text node inside each shopping row, in document order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.leads: list[str] = []
        self._depth = 0
        self._svg = 0
        self._done = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = (dict(attrs).get("class") or "").split()
        if self._depth == 0:
            if tag == "div" and "shop-row" in classes:
                self._depth = 1
                self._svg = 0
                self._done = False
                self._buf = []
            return
        if tag in VOID_TAGS:
            return
        self._depth += 1
        if tag == "svg":
            self._svg += 1

    def handle_endtag(self, tag: str) -> None:
        if self._depth == 0 or tag in VOID_TAGS:
            return
        if tag == "svg" and self._svg:
            self._svg -= 1
        self._depth -= 1
        if self._depth == 0:
            self.leads.append(" ".join(self._buf))

    def handle_data(self, data: str) -> None:
        if not self._depth or self._done or self._svg:
            return
        text = " ".join(data.split())
        if text:
            self._buf.append(text)
            self._done = True


def row_leads(html: str) -> list[str]:
    parser = RowLeads()
    parser.feed(html)
    return parser.leads


def outside_sheets(html: str) -> str:
    return re.sub(r"<dialog\b[^>]*>.*?</dialog>", "", html, flags=re.S)


def to_get(html: str) -> str:
    match = re.search(r'<p class="meta">(.*?)</p>', html, re.S)
    assert match is not None
    text = " ".join(re.sub(r"<[^>]+>", "", match.group(1)).split())
    found = SHOP_META.fullmatch(text)
    assert found is not None, text
    return found.group(1)


def basket_html(html: str) -> str | None:
    for block in re.findall(r"<details\b[^>]*>.*?</details>", html, flags=re.S):
        if "In basket" in block:
            return block
    return None


def plan_sauce(session: Session, user: User) -> None:
    recipe = save_imported_recipe(
        session,
        user.id,
        RawRecipe(
            title="Steak sauce",
            ingredients=["9 ml worcestershire sauce"],
            servings=1,
            source_url="https://example.com/have-it-sauce",
        ),
        source=RecipeSource.URL,
    )
    sauce = ing(session, "worcestershire sauce")
    record_event(session, user.id, sauce, reason=EventReason.MANUAL, level=0)
    line = recipe.ingredients[0]
    line.ingredient_id = sauce.id
    line.quantity = 9
    line.unit = "ml"
    line.quantity_is_vague = False
    line.is_ignored = False
    session.add(
        MealPlanEntry(
            user_id=user.id,
            plan_date=date.today(),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=1,
        )
    )
    session.commit()


def sheet(html: str, sheet_id: str) -> str:
    match = re.search(
        rf'<dialog class="sheet" id="{re.escape(sheet_id)}"[\s\S]*?</dialog>',
        html,
    )
    assert match is not None, sheet_id
    return match.group(0)


def undo_action(html: str) -> str:
    match = re.search(
        r'action="([^"]+)"[^>]*>\s*(?:<input[^>]*>\s*)*<button type="submit">Undo</button>', html
    )
    assert match is not None
    return unescape(match.group(1))


def undo_form(html: str) -> tuple[str, dict[str, str]]:
    match = re.search(
        r'<form method="post" action="([^"]+)"[^>]*>'
        r'((?:\s*<input type="hidden" name="[^"]*" value="[^"]*">)*)'
        r'\s*<button type="submit">Undo</button>',
        html,
    )
    assert match is not None
    action = unescape(match.group(1))
    fields = {
        unescape(name): unescape(value)
        for name, value in re.findall(r'name="([^"]*)" value="([^"]*)"', match.group(2))
    }
    assert action == undo_action(html)
    return action, fields


def pantry_level(session: Session, user_id: int, ingredient_id: int) -> float:
    held = session.scalar(
        select(PantryItem).where(
            PantryItem.user_id == user_id,
            PantryItem.ingredient_id == ingredient_id,
        )
    )
    return 0.0 if held is None else held.quantity


def plan_recipe(session: Session, user: User, title: str, url: str) -> Recipe:
    recipe = save_imported_recipe(
        session,
        user.id,
        RawRecipe(
            title=title,
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url=url,
        ),
        source=RecipeSource.URL,
    )
    pasta = next(line.ingredient for line in recipe.ingredients if line.ingredient is not None)
    record_event(session, user.id, pasta, reason=EventReason.MANUAL, level=0)
    session.commit()
    return recipe


def ledger(session: Session, user: User, ingredient: CanonicalIngredient) -> list[InventoryEvent]:
    session.expire_all()
    return list(
        session.scalars(
            select(InventoryEvent).where(
                InventoryEvent.user_id == user.id,
                InventoryEvent.ingredient_id == ingredient.id,
            )
        )
    )


def pasta_recipe(session: Session, user: User, servings: int = 4):
    return save_imported_recipe(
        session,
        user.id,
        RawRecipe(
            title="Pasta Night",
            ingredients=["400 g spaghetti"],
            servings=servings,
            source_url="https://example.com/pasta-servings",
        ),
        source=RecipeSource.URL,
    )


def needed(session: Session, user: User, ingredient: CanonicalIngredient) -> float:
    session.expire_all()
    return sum(
        item.needed_qty
        for item in session.scalars(
            select(ShoppingListItem).where(ShoppingListItem.ingredient_id == ingredient.id)
        )
    )


def check_form(page: str, ingredient_id: int) -> str:
    marker = f'action="/pantry/{ingredient_id}/check"'
    start = page.index(marker)
    return page[start:page.index("</form>", start)]


def input_value(form: str, name: str) -> str:
    match = re.search(rf'name="{name}"[^>]*value="([^"]*)"', form)
    assert match is not None, name
    return match.group(1)


def shown_level(page: str, ingredient_id: int) -> tuple[str, str]:
    form = check_form(page, ingredient_id)
    unit = re.search(r'class="qty-unit"[^>]*>([^<]*)<', form)
    assert unit is not None
    return input_value(form, "quantity"), unit.group(1)


def mark(page: str, name: str) -> str | None:
    """The bubble on this row only. The next title starts the next row."""
    start = page.index(f'class="list-row-title">{name}')
    ends = [
        i for i in (
            page.find('class="list-row-sub"', start),
            page.find('class="list-row-trail"', start),
        ) if i != -1
    ]
    match = re.search(r'class="conf (low|med)"', page[start:min(ends)])
    return match.group(1) if match else None


def load_macros():
    from souschef.web.templating import templates

    return templates.env.get_template("macros.html").module


def row_titles(page: str) -> list[str]:
    return re.findall(r'class="list-row-title">(.*?)</span>', page)
