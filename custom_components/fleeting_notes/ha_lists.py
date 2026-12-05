"""Read and change Home Assistant's own to-do lists (Shopping List, Local To-do, …)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CONF_SHOPPING_LIST, CONF_TODO_LIST
from .lists import Item, Ops

_LOGGER = logging.getLogger(__name__)

_TODO_NAMES = {"todo", "to do", "to-do", "to_do", "todo list", "to-do list"}


class HaLists:
    """The to-do lists a linked note mirrors, through the todo.* services."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        self.hass = hass
        self.entry = entry  # options are read live: changing them needs no reload

    def entity_for(self, kind: str) -> str | None:
        """The list for "shopping" or "todo": chosen in the options, else found."""
        chosen = (self.entry.options or {}).get(CONF_SHOPPING_LIST if kind == "shopping" else CONF_TODO_LIST)
        if chosen:
            return chosen if self.hass.states.get(chosen) else None
        entries = [e for e in er.async_get(self.hass).entities.values() if e.domain == "todo" and not e.disabled_by]
        if kind == "shopping":
            found = [e.entity_id for e in entries if e.platform == "shopping_list"]
            return found[0] if found else None
        local = [e for e in entries if e.platform == "local_todo"]
        named = [
            e.entity_id for e in local
            if (e.name or e.original_name or "").strip().casefold() in _TODO_NAMES
            or e.entity_id in ("todo.todo", "todo.to_do")
        ]
        if named:
            return named[0]
        return local[0].entity_id if len(local) == 1 else None

    async def items(self, entity_id: str) -> list[dict[str, Any]]:
        """[{uid, text, done}] in the list's own order."""
        res = await self.hass.services.async_call(
            "todo", "get_items", {"entity_id": entity_id}, blocking=True, return_response=True
        )
        raw = ((res or {}).get(entity_id) or {}).get("items") or []
        return [
            {"uid": i.get("uid"), "text": (i.get("summary") or "").strip(), "done": i.get("status") == "completed"}
            for i in raw
            if (i.get("summary") or "").strip()
        ]

    async def hass_call(self, service: str, data: dict[str, Any]) -> None:
        await self.hass.services.async_call("todo", service, data, blocking=True)

    async def apply(self, entity_id: str, ops: Ops) -> None:
        """Make the changes; where Home Assistant changed the same item meanwhile, it wins.

        * a removal only removes an item that is still as the edit saw it (an item
          ticked or unticked in Home Assistant meanwhile stays);
        * a tick only changes an item that is still as the edit saw it;
        * an added item that Home Assistant already has is not added again.
        """
        current = await self.items(entity_id)

        def take(text: str, done: bool | None) -> dict[str, Any] | None:
            key = text.casefold()
            match = [i for i in current if i["text"].casefold() == key and (done is None or i["done"] == done)]
            if match:
                current.remove(match[0])
                return match[0]
            return None

        async def call(service: str, data: dict[str, Any]) -> None:
            await self.hass_call(service, {"entity_id": entity_id, **data})

        for text, done in ops.remove:
            if (item := take(text, done)) is not None:
                await call("remove_item", {"item": [item["uid"] or item["text"]]})
        for text, done in ops.status:
            item = take(text, not done)
            if item is not None and item["done"] != done:
                await call("update_item", {"item": item["uid"] or item["text"], "status": "completed" if done else "needs_action"})
        for text, done in ops.add:
            if take(text, None) is not None:
                continue  # Home Assistant has it already: no duplicate
            await call("add_item", {"item": text})
            if done:
                await call("update_item", {"item": text, "status": "completed"})


def to_items(raw: list[dict[str, Any]]) -> list[Item]:
    return [(i["text"], bool(i["done"])) for i in raw]
