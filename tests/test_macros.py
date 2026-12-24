"""Template macros and filters."""

from __future__ import annotations

from tests.helpers import load_macros


def test_confidence_mark_follows_certainty_thresholds() -> None:
    from souschef.web.templating import templates

    macros = templates.env.get_template("macros.html").module

    def tier(certainty: float, gone: bool = False) -> str:
        html = str(macros.confidence_mark(certainty, gone))
        if 'class="conf low"' in html:
            return "low?"
        if 'class="conf med"' in html:
            return "med~"
        return "" if "conf" not in html else "unknown"

    assert tier(1.0) == tier(0.6) == ""
    assert tier(0.59) == tier(0.01) == "med~"
    assert tier(0.0) == tier(1.0, gone=True) == "low?"


def test_macros_row_renders_link_sheet_and_plain_variants() -> None:
    macros = load_macros()
    link = str(macros.row("Pasta", sub="You have everything", value="20 min", href="/recipes/1"))
    assert link.startswith('<a class="list-row" href="/recipes/1"')
    assert 'class="list-row-title">Pasta<' in link
    assert 'class="list-row-sub">You have everything<' in link
    assert 'class="list-row-value">20 min<' in link

    button = str(macros.row("Rice", sheet="rice-sheet"))
    assert button.startswith('<button class="list-row" type="button" data-sheet="rice-sheet"')
    assert "list-row-sub" not in button

    assert str(macros.row("Plain")).startswith('<div class="list-row"')


def test_macros_group_header_shows_the_count_only_when_given() -> None:
    macros = load_macros()
    assert 'class="count">3<' in str(macros.group_header("Ready", 3))
    assert 'class="count"' not in str(macros.group_header("Ready"))


def test_macros_sheet_toast_and_sticky_bar() -> None:
    from souschef.web.templating import templates

    env = templates.env
    page = env.from_string(
        '{% from "macros.html" import sheet, toast, sticky_bar %}'
        '{% call sheet("pick", "Pick one") %}<p>body</p>{% endcall %}'
        '{{ toast("Removed", "/undo/1") }}{{ toast("Saved") }}'
        '{% call sticky_bar() %}<button>Go</button>{% endcall %}'
    ).render()
    assert '<dialog class="sheet" id="pick"' in page
    assert 'id="pick-body"><p>body</p>' in page
    assert "data-sheet-close" in page
    assert page.count('class="toast"') == 2
    assert 'action="/undo/1"' in page
    assert page.count(">Undo<") == 1
    assert '<div class="sticky-bar"><button>Go</button></div>' in page


def test_picker_macro_renders_the_hidden_input_and_the_sheet_search() -> None:
    from souschef.web.templating import templates

    page = templates.env.from_string(
        '{% from "macros.html" import picker %}'
        "{{ picker('ingredient_id', 'Ingredient', 'ingredient', 'chicken breast') }}"
    ).render()
    assert '<input type="hidden" name="ingredient_id" value="chicken breast">' in page
    assert 'hx-get="/pick/ingredient"' in page
    assert "data-picker-query" in page
    assert "chicken breast" in page

    recipe = templates.env.from_string(
        '{% from "macros.html" import picker %}'
        "{{ picker('recipe_id', 'Recipe', 'recipe', '') }}"
    ).render()
    assert 'name="recipe_id"' in recipe
    assert 'hx-get="/pick/recipe"' in recipe
    assert 'data-picker-query' in recipe
