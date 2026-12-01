"""Pure note helpers: merging (LWW), tombstones, formatting for to-do items, building notes.

No Home Assistant imports so this can be unit tested standalone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import time
from typing import Any
import uuid

from .const import PHOTO_MARKER, PIN_PREFIX, VOICE_MARKER


def now_ms() -> int:
    """Current time in integer milliseconds since epoch."""
    return int(time.time() * 1000)


def next_updated_at(note: dict[str, Any] | None) -> int:
    """A timestamp guaranteed to beat the note's current updatedAt."""
    current = int(note.get("updatedAt", 0)) if note else 0
    return max(now_ms(), current + 1)


# Fields of the note object (docs/API.md "Note object"). ``audio`` and
# ``image`` are received but never stored or sent: Home Assistant only keeps the
# voice/photo note metadata. Leaving ``image`` out of a sent photo note keeps the
# other side's copy.
# ``completedAt`` (ms) marks a note ticked off in Home Assistant's to-do list.
# It is Home Assistant's own state, not part of the note protocol: never sent,
# and ignored if another device ever sent it.
COMPLETED_FIELD = "completedAt"
LOCAL_ONLY_FIELDS = ("audio", "hasAudio", "image", COMPLETED_FIELD)

PHOTO_TITLE = f"{PHOTO_MARKER} Photo"
# Shown instead of the photo: the image itself stays end-to-end encrypted.
PHOTO_LINE = f"{PHOTO_MARKER} Photo: open this note in the Fleeting Notes app or Obsidian to see it"
_PHOTO_LINK_RE = re.compile(
    r"^\s*!\[[^\]]*\]\(/local/fleeting_notes/[^)\s]+\)\s*$"  # left by an early 0.3.0 build
)


@dataclass
class MergeResult:
    """What changed when merging a batch of received notes."""

    new: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.new or self.updated or self.removed)


def _ts(note: dict[str, Any] | None, key: str = "updatedAt") -> int:
    try:
        return int((note or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0


def clean_incoming(note: dict[str, Any]) -> dict[str, Any]:
    """A received note as Home Assistant stores it (no audio bytes)."""
    out = {k: v for k, v in note.items() if k not in LOCAL_ONLY_FIELDS}
    out["updatedAt"] = _ts(note)
    out["createdAt"] = _ts(note, "createdAt") or out["updatedAt"]
    out["deleted"] = bool(note.get("deleted"))
    return out


def make_tombstone(note: dict[str, Any], updated_at: int) -> dict[str, Any]:
    """A local tombstone: just enough to win LWW against older copies."""
    return {
        "id": note["id"],
        "title": "",
        "type": note.get("type") or "text",
        "body": "",
        "pinned": False,
        "mode": note.get("mode") or "sync",
        "createdAt": _ts(note, "createdAt") or updated_at,
        "updatedAt": updated_at,
        "deleted": True,
    }


def outgoing(note: dict[str, Any]) -> dict[str, Any]:
    """The note object Home Assistant encrypts and sends."""
    return {k: v for k, v in note.items() if k not in LOCAL_ONLY_FIELDS}


def merge_remote(
    local: dict[str, dict[str, Any]], remote: list[dict[str, Any]]
) -> MergeResult:
    """Merge received notes into ``local`` in place (last-write-wins on updatedAt).

    Rules (docs/API.md "Note object"):
    * a note is applied only if it is new or its updatedAt is higher than the
      local copy's (receiving the same version twice is a no-op);
    * a tombstoned **sync** note replaces the local copy with a tombstone;
    * a tombstoned **push** note never removes the local copy: Home Assistant
      is the destination of push notes and keeps them;
    * local tombstones (sync and push) stop older copies from coming back;
    * a newer version of a note ticked off in Home Assistant stays ticked off
      (``completedAt`` is local, so it is carried over from the local copy).
    """
    result = MergeResult()
    for note in remote:
        if not isinstance(note, dict) or not isinstance(note.get("id"), str):
            continue
        note_id = note["id"]
        incoming = clean_incoming(note)
        existing = local.get(note_id)
        if existing is not None and incoming["updatedAt"] <= _ts(existing):
            continue
        visible = existing is not None and not existing.get("deleted")

        if incoming["deleted"]:
            if incoming.get("mode") == "push":
                continue  # delivered everywhere: keep HA's copy
            local[note_id] = make_tombstone(incoming, incoming["updatedAt"])
            if visible:
                result.removed.append(note_id)
            continue

        if visible and existing.get(COMPLETED_FIELD):
            incoming[COMPLETED_FIELD] = existing[COMPLETED_FIELD]
        local[note_id] = incoming
        (result.updated if visible else result.new).append(note_id)
    return result


def prune_tombstones(
    local: dict[str, dict[str, Any]], now: int, ttl: int, keep: set[str]
) -> list[str]:
    """Forget tombstones older than ``ttl`` ms (except ids in ``keep``)."""
    old = [
        note_id
        for note_id, note in local.items()
        if note.get("deleted") and note_id not in keep and now - _ts(note) > ttl
    ]
    for note_id in old:
        del local[note_id]
    return old


def build_note(
    title: str, body: str = "", pinned: bool = False, note_type: str | None = None
) -> dict[str, Any]:
    """Build a brand new sync note created from Home Assistant."""
    ts = now_ms()
    body = body or ""
    if note_type is None:
        note_type = "bullet" if body.startswith("- ") else "text"
    return {
        "id": str(uuid.uuid4()),
        "title": title or "",
        "type": note_type,
        "body": body,
        "pinned": bool(pinned),
        "mode": "sync",
        "createdAt": ts,
        "updatedAt": ts,
        "deleted": False,
    }


def format_duration(seconds: Any) -> str:
    """42 -> '0:42', 3725 -> '1:02:05'."""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    hours, rem = divmod(max(total, 0), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def voice_line(note: dict[str, Any]) -> str:
    """The informational line added to voice note descriptions."""
    if note.get("audioDuration") is not None:
        return f"{VOICE_MARKER} Voice note ({format_duration(note['audioDuration'])})"
    return f"{VOICE_MARKER} Voice note"


def to_summary(note: dict[str, Any]) -> str:
    """To-do summary for a note."""
    title = (note.get("title") or "").strip()
    if not title:
        body = (note.get("body") or "").strip()
        if note.get("type") == "photo":
            title = PHOTO_TITLE
        elif body:
            title = body.splitlines()[0][:80]
        else:
            title = "Voice note" if note.get("type") == "voice" else "Untitled note"
    return f"{PIN_PREFIX}{title}" if note.get("pinned") else title


def to_description(note: dict[str, Any]) -> str | None:
    """To-do description for a note (body + voice / photo info line)."""
    body = note.get("body") or ""
    if note.get("type") == "photo":
        line = PHOTO_LINE
        body = f"{body.rstrip()}\n\n{line}" if body.strip() else line
    elif note.get("type") == "voice":
        line = voice_line(note)
        body = f"{body.rstrip()}\n\n{line}" if body.strip() else line
    return body or None


def parse_summary(summary: str | None) -> tuple[str, bool]:
    """Split a to-do summary into (title, pinned)."""
    summary = (summary or "").strip()
    pin = PIN_PREFIX.strip()
    if summary.startswith(pin):
        return summary[len(pin) :].strip(), True
    return summary, False


def parse_description(description: str | None) -> str:
    """Turn a to-do description back into a note body.

    Drops the voice / photo info line added by to_description (and old photo links).
    """
    if not description:
        return ""
    lines = description.rstrip().split("\n")
    if lines and (lines[-1].startswith(VOICE_MARKER) or lines[-1].strip() == PHOTO_LINE):
        lines = lines[:-1]
        while lines and not lines[-1].strip():
            lines.pop()
    kept = [line for line in lines if not _PHOTO_LINK_RE.match(line)]
    if len(kept) != len(lines):
        while kept and not kept[0].strip():
            kept.pop(0)
    return "\n".join(kept).rstrip()


def title_from_summary(note: dict[str, Any] | None, title: str) -> str:
    """A to-do summary edited back into a title.

    An untitled photo note shows a placeholder summary; leaving it unchanged
    must not turn the placeholder into the note's title.
    """
    if (
        note is not None
        and note.get("type") == "photo"
        and not (note.get("title") or "").strip()
        and title == PHOTO_TITLE
    ):
        return ""
    return title


def is_completed(note: dict[str, Any]) -> bool:
    """Ticked off in Home Assistant's to-do list."""
    return bool(note.get(COMPLETED_FIELD))


def sort_key(note: dict[str, Any]) -> tuple:
    """Open notes before completed ones; then pinned first, newest first."""
    return (
        1 if is_completed(note) else 0,
        0 if note.get("pinned") else 1,
        -int(note.get("createdAt") or note.get("updatedAt") or 0),
    )
