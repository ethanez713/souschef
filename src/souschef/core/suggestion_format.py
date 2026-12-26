"""The shape of a pantry suggestion, whichever AI wrote it and however it arrived.

Standard library only: the connector ships this file and nothing else of the app.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

PLACES = ("fridge", "freezer", "pantry", "other")
HAVE, GONE, BOUGHT = "have", "gone", "bought"
STATUSES = (HAVE, GONE, BOUGHT)
EXAMPLE_SOURCE = "your name, such as Claude"
COUNT_RULE = (
    "Use count only for food counted one by one, such as eggs or apples. For a jar, bottle, "
    "can, bag, tub or bunch, estimate the weight or volume of what is left in it, and put what "
    "you saw in the note, such as '1 jar, half full'."
)
VIDEO_RULE = (
    "In a video, go by how things stand at the end. Food taken out and not put back is gone; "
    "food only held up to show, or out of view, isn't."
)
RECEIPT_RULE = (
    "For a receipt or an order, use status bought, with only what was bought as the amount: it is "
    "added to what is already there. Multiply packs by their size, so 2 bags of 1 lb is 2 lb, and "
    "estimate a size that isn't printed. Spell out shortened names. Leave out anything that isn't "
    "food, and anything refunded."
)

MOST_CHANGES = 100
MOST_WAITING = 300
MOST_AMOUNT = 1_000_000
LONGEST = {"food": 80, "unit": 24, "note": 200, "source": 30}
LONGEST_PASTE = 60_000

CHANGES_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MOST_CHANGES,
    "items": {
        "type": "object",
        "properties": {
            "food": {
                "type": "string",
                "maxLength": LONGEST["food"],
                "description": "Plain food name, no brand. Reuse the pantry's own name for it.",
            },
            "status": {
                "type": "string",
                "enum": list(STATUSES),
                "description": (
                    "have for food you can see, bought for food on a receipt or order, and gone "
                    "only when you know there is none left."
                ),
            },
            "amount": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": MOST_AMOUNT,
                "description": (
                    "All there is of it, not the change. With status bought, only what was "
                    "bought. A rough estimate is fine. Leave out if you can't tell."
                ),
            },
            "unit": {
                "type": "string",
                "maxLength": LONGEST["unit"],
                "description": f"count, g, kg, oz, lb, ml, l, cups, tbsp or tsp. {COUNT_RULE}",
            },
            "place": {"type": "string", "enum": list(PLACES)},
            "note": {
                "type": "string",
                "maxLength": LONGEST["note"],
                "description": "Only what helps the person decide, such as 'half a carton'.",
            },
        },
        "required": ["food", "status"],
        "additionalProperties": False,
    },
}


class FormatError(ValueError):
    """What is wrong with a suggestion, in words for whoever sent it."""


@dataclass(frozen=True)
class Change:
    food: str
    status: str
    amount: float | None = None
    unit: str | None = None
    place: str | None = None
    note: str | None = None


def parse_changes(raw: object) -> list[Change]:
    if not isinstance(raw, list) or not raw:
        raise FormatError("changes has to be a list with at least one food in it.")
    if len(raw) > MOST_CHANGES:
        raise FormatError(f"Send {MOST_CHANGES} changes at a time, not {len(raw)}.")
    return [_change(number, entry) for number, entry in enumerate(raw, start=1)]


def _change(number: int, entry: object) -> Change:
    if not isinstance(entry, dict):
        raise FormatError(f"Change {number} is not an object.")
    food = clean_text(entry.get("food"), "food", number)
    if food is None:
        raise FormatError(f"Change {number} has no food name.")
    status = entry.get("status")
    if status not in STATUSES:
        raise FormatError(f"Change {number} ({food}): status is one of {', '.join(STATUSES)}.")
    place = entry.get("place")
    if place is not None and place not in PLACES:
        raise FormatError(f"Change {number} ({food}): place is one of {', '.join(PLACES)}.")
    amount = _amount(entry.get("amount"), number, food)
    if status == BOUGHT and amount == 0:
        raise FormatError(f"Change {number} ({food}): bought needs an amount above zero, or none.")
    return Change(
        food=food,
        status=GONE if amount == 0 else status,
        amount=amount or None,
        unit=clean_text(entry.get("unit"), "unit", number),
        place=place,
        note=clean_text(entry.get("note"), "note", number),
    )


def _amount(value: object, number: int, food: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise FormatError(f"Change {number} ({food}): amount has to be a number.")
    if not 0 <= value <= MOST_AMOUNT or not math.isfinite(value):
        raise FormatError(f"Change {number} ({food}): amount is out of range.")
    return float(value)


def clean_text(value: object, field: str, number: int = 0) -> str | None:
    """One line of printable text, or None when there is none."""
    where = f"Change {number}: {field}" if number else field
    if value is None:
        return None
    if not isinstance(value, str):
        raise FormatError(f"{where} has to be text.")
    if len(value) > 10 * LONGEST[field]:
        raise FormatError(f"{where} is too long.")
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if len(text) > LONGEST[field]:
        raise FormatError(f"{where} is longer than {LONGEST[field]} characters.")
    return text or None


def parse_paste(text: str) -> tuple[str, list[Change]]:
    """The source and changes in an AI's reply, whatever chat surrounds the block."""
    if len(text) > LONGEST_PASTE:
        raise FormatError("That is too long to be a pantry reply.")
    block = _block_in(text)
    if block is None and EXAMPLE_SOURCE in text:
        raise FormatError(
            "That is the question for the AI. Send it to the AI with your photo, video or "
            "receipt, then paste its reply here."
        )
    if block is None and '"changes"' in text:
        raise FormatError("That reply looks cut short. Copy all of it and paste it again.")
    if block is None:
        raise FormatError(
            "No list of food found in that. Paste the AI's whole reply. If it only chatted, "
            "send it the instructions again."
        )
    return clean_text(block.get("source"), "source") or "AI", parse_changes(block["changes"])


def _block_in(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    start = text.find("{")
    for _attempt in range(50):
        if start < 0:
            break
        try:
            found, _end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            found = None
        if (
            isinstance(found, dict)
            and "changes" in found
            and found.get("source") != EXAMPLE_SOURCE
        ):
            return found
        start = text.find("{", start + 1)
    return None


def paste_instructions(foods: list[str]) -> str:
    example = {
        "source": EXAMPLE_SOURCE,
        "changes": [
            {"food": "eggs", "status": HAVE, "amount": 6, "unit": "count", "place": "fridge"},
            {"food": "milk", "status": HAVE, "amount": 2, "unit": "cups", "note": "half a carton"},
            {"food": "butter", "status": GONE},
            {"food": "rice", "status": BOUGHT, "amount": 2, "unit": "lb"},
        ],
    }
    lines = [
        "Work out what food I have from the photos, video, receipt or message I send you, "
        "then reply with one JSON code block in this form:",
        json.dumps(example, ensure_ascii=False, indent=2),
        "",
        "- amount is all there is of that food, not the change, unless the status is bought. "
        "A rough estimate is fine. Leave it out if you can't tell.",
        f"- unit is count, g, kg, oz, lb, ml, l, cups, tbsp or tsp. {COUNT_RULE}",
        f"- place is {', '.join(PLACES)}.",
        "- status is gone only when I say so or you can see it is empty. "
        "Don't mention food you simply can't see.",
        f"- {VIDEO_RULE}",
        f"- {RECEIPT_RULE}",
        f"- At most {MOST_CHANGES} changes, one per food, with plain names and no brands.",
    ]
    if foods:
        lines += ["", "Use these names for food I already track:", ", ".join(foods)]
    return "\n".join(lines)
