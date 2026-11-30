"""Photo notes in Home Assistant.

Photos stay end-to-end encrypted between the app and Obsidian: Home Assistant
receives the image bytes but never stores or serves them. The to-do item shows
a "📷 Photo" line instead. An early 0.3.0 build wrote photos to
``<config>/www/fleeting_notes``; ``remove_photo_dir`` deletes that folder.
No Home Assistant imports, so this can be tested standalone (blocking IO: call
it in the executor).
"""

from __future__ import annotations

import os
import shutil

PHOTO_SUBDIR = ("www", "fleeting_notes")


def remove_photo_dir(directory: str) -> bool:
    """Delete the old photo folder if it exists. Returns True if it did."""
    if not os.path.isdir(directory):
        return False
    shutil.rmtree(directory, ignore_errors=True)
    return True
