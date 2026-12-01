"""To-do list entity exposing Fleeting Notes inside Home Assistant."""

from __future__ import annotations

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import FleetingNotesConfigEntry, FleetingNotesCoordinator
from .entity import FleetingNotesEntity
from .notes import (
    is_completed,
    parse_description,
    parse_summary,
    sort_key,
    title_from_summary,
    to_description,
    to_summary,
)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FleetingNotesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the notes to-do list."""
    async_add_entities([FleetingNotesTodoList(entry.runtime_data)])


class FleetingNotesTodoList(FleetingNotesEntity, TodoListEntity):
    """All notes as a to-do list named "Fleeting Notes"."""

    _attr_name = None  # use the device name: "Fleeting Notes"
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(self, coordinator: FleetingNotesCoordinator) -> None:
        super().__init__(coordinator, "notes")

    @property
    def todo_items(self) -> list[TodoItem]:
        """Current notes as to-do items."""
        notes = sorted(self.coordinator.visible_notes, key=sort_key)
        return [
            TodoItem(
                uid=note["id"],
                summary=to_summary(note),
                description=to_description(note),
                status=(
                    TodoItemStatus.COMPLETED
                    if is_completed(note)
                    else TodoItemStatus.NEEDS_ACTION
                ),
            )
            for note in notes
        ]

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Create a new sync note from Home Assistant."""
        title, pinned = parse_summary(item.summary)
        await self.coordinator.async_create_note(
            title, parse_description(item.description), pinned
        )

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Edit a note and/or tick it off.

        Completed is Home Assistant's own state (never synced); "Remove
        completed items" then deletes those notes via async_delete_todo_items.
        """
        assert item.uid
        title, pinned = parse_summary(item.summary)
        title = title_from_summary(self.coordinator.notes.get(item.uid), title)
        await self.coordinator.async_update_note(
            item.uid,
            title=title,
            body=parse_description(item.description),
            pinned=pinned,
        )
        if item.status is not None:
            await self.coordinator.async_set_completed(
                item.uid, item.status == TodoItemStatus.COMPLETED
            )

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete notes."""
        await self.coordinator.async_delete_notes(uids)
