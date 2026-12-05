"""Link a Fleeting Notes checklist note to a Home Assistant to-do list.

The app creates the note with a fixed id (Settings → "Sync my Home Assistant shopping
list / to-do list"). Home Assistant's list is the real one; the note mirrors it:

* a change made in Home Assistant (dashboard, voice, automations) becomes a new
  version of the note, sent to the app and Obsidian;
* a version of the note edited elsewhere is compared with the version it was made
  on (its *base*) and only those changes are applied to the list, item by item. So
  "milk" added in the app and "bread" added in Home Assistant both survive, which a
  whole-note "newest wins" would not do.

Everything here is pure (no Home Assistant imports) so it can be tested on its own.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import re
from typing import Any

# Note id -> which list. The app uses the same ids.
LIST_NOTES: dict[str, str] = {
    "ha-list-shopping": "shopping",
    "ha-list-todo": "todo",
}
LIST_TITLES = {"shopping": "Shopping list", "todo": "To-do"}
HISTORY_SIZE = 30

Item = tuple[str, bool]  # (text, done)

_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[( |x|X)\]\s*)?(.*)$")


def parse_items(body: str | None) -> list[Item]:
    """The checklist in a note body: "- [ ] milk", "- [x] bread", "- eggs"."""
    items: list[Item] = []
    for line in (body or "").splitlines():
        m = _LINE.match(line)
        text = (m.group(2) if m else line).strip()
        if text:
            items.append((text, bool(m and m.group(1) and m.group(1) in "xX")))
    return items


def render_items(items: list[Item]) -> str:
    return "\n".join(f"- [{'x' if done else ' '}] {text}" for text, done in items)


def _groups(items: list[Item]) -> dict[str, list[bool]]:
    out: dict[str, list[bool]] = defaultdict(list)
    for text, done in items:
        out[text.casefold()].append(done)
    return out


def distance(a: list[Item], b: list[Item]) -> int:
    ga, gb = _groups(a), _groups(b)
    d = 0
    for key in set(ga) | set(gb):
        la, lb = sorted(ga.get(key, [])), sorted(gb.get(key, []))
        d += abs(len(la) - len(lb)) + sum(x != y for x, y in zip(la, lb))
    return d


@dataclass
class Ops:
    add: list[Item] = field(default_factory=list)
    remove: list[Item] = field(default_factory=list)
    status: list[Item] = field(default_factory=list)  # (text, new done)

    def __bool__(self) -> bool:
        return bool(self.add or self.remove or self.status)


def diff(base: list[Item], new: list[Item]) -> Ops:
    """What changed from ``base`` to ``new``, per item (matched by text)."""
    ops = Ops()
    gb, gn = _groups(base), _groups(new)
    shown = {t.casefold(): t for t, _ in base + new}
    for key in list(dict.fromkeys([t.casefold() for t, _ in base + new])):
        b, n = list(gb.get(key, [])), list(gn.get(key, []))
        # Pair up items in the same state first, then the rest are status changes.
        for st in (False, True):
            while st in b and st in n:
                b.remove(st)
                n.remove(st)
        while b and n:
            ops.status.append((shown[key], n.pop(0)))
            b.pop(0)
        ops.add += [(shown[key], st) for st in n]
        ops.remove += [(shown[key], st) for st in b]
    return ops


def first_link_ops(current: list[Item], new: list[Item]) -> Ops:
    """No history yet: keep everything in Home Assistant, add what the note has extra."""
    have = {t.casefold() for t, _ in current}
    return Ops(add=[(t, d) for t, d in new if t.casefold() not in have])


def pick_base(history: dict[str, list[Item]], note: dict[str, Any], new: list[Item]) -> list[Item] | None:
    """The version this edit was made on.

    The app says so (``baseAt``). Otherwise (Obsidian) take the known version that is
    closest to the edit: someone edits what they saw, usually changing little.
    """
    if not history:
        return None
    base_at = note.get("baseAt")
    if base_at is not None and str(base_at) in history:
        return history[str(base_at)]
    best = min(history, key=lambda k: (distance(history[k], new), -int(k)))
    return history[best]


def remember(history: dict[str, list[Item]], updated_at: int, items: list[Item]) -> None:
    history[str(updated_at)] = [(t, bool(d)) for t, d in items]
    for k in sorted(history, key=int)[:-HISTORY_SIZE]:
        del history[k]
