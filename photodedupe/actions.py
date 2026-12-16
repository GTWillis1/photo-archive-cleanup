"""Safe file removal with undo.

"Deleting" moves the file into a holding folder (by default
`<library>/_removed_duplicates`, which the scanner ignores), keeping its
relative folder structure. Every move is logged to a CSV there, and the last
actions can be undone. Delete the holding folder yourself once you're happy.
"""
from __future__ import annotations

import csv
import datetime as _dt
import os
import shutil
from typing import List, Tuple

HOLDING_DIR_NAME = "_removed_duplicates"


def default_holding_dir(root: str) -> str:
    return os.path.join(os.path.normpath(os.path.abspath(root)), HOLDING_DIR_NAME)


class Remover:
    def __init__(self, root: str, holding_dir: str):
        self.root = os.path.normpath(os.path.abspath(root))
        self.holding = os.path.normpath(os.path.abspath(holding_dir))
        self.log_path = os.path.join(self.holding, "removal_log.csv")

    def _dest_for(self, src: str) -> str:
        try:
            rel = os.path.relpath(src, self.root)
            if rel.startswith(".."):
                raise ValueError
        except ValueError:  # different drive on Windows, or outside root
            drive, rest = os.path.splitdrive(os.path.abspath(src))
            rel = os.path.join(drive.replace(":", "").replace("\\", "_"), rest.lstrip("\\/"))
        dst = os.path.join(self.holding, rel)
        base, ext = os.path.splitext(dst)
        n = 1
        while os.path.exists(dst):
            dst = f"{base} ({n}){ext}"
            n += 1
        return dst

    def _log(self, action: str, src: str, dst: str) -> None:
        os.makedirs(self.holding, exist_ok=True)
        new = not os.path.exists(self.log_path)
        with open(self.log_path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["timestamp", "action", "original_path", "moved_to"])
            w.writerow([_dt.datetime.now().isoformat(timespec="seconds"), action, src, dst])

    def remove(self, src: str) -> str:
        dst = self._dest_for(src)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        self._log("removed", src, dst)
        return dst

    def restore(self, src: str, dst: str) -> None:
        if os.path.exists(src):
            raise FileExistsError(f"Can't restore: {src} already exists")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        shutil.move(dst, src)
        self._log("restored", src, dst)


class UndoStack:
    """Each entry: ("remove", [(original, moved_to), ...]) or ("done", [paths])."""

    def __init__(self, limit: int = 500):
        self.items: List[Tuple[str, list]] = []
        self.limit = limit

    def push(self, kind: str, payload: list) -> None:
        self.items.append((kind, payload))
        del self.items[: -self.limit]

    def pop(self):
        return self.items.pop() if self.items else None
