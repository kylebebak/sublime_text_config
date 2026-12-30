"""
Remembers recently accessed files, globally and per project, and lists them in a quick panel with a preview.

A minimal rewrite of https://github.com/FichteFoll/FileHistory. History lives in `User/FileHistory.json`.
"""

from __future__ import annotations

import json
import os
import time
from typing import TypedDict

import sublime
import sublime_plugin

GLOBAL_KEY = "global"
MAX_ENTRIES = 100
SAVE_DELAY_MS = 1000


class HistoryEntry(TypedDict):
    file_name: str
    timestamp_s: int


entries_by_project_key: dict[str, list[HistoryEntry]] = {}
save_pending = False
# Highlighting an already open file in the panel focuses it, which shouldn't count as accessing it
panel_open = False


def history_path() -> str:
    return os.path.join(sublime.packages_path(), "User", "FileHistory.json")


def load_history() -> None:
    entries_by_project_key.clear()
    try:
        with open(history_path()) as f:
            entries_by_project_key.update(json.load(f))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        print(f"[FileHistory] couldn't read {history_path()}: {e}")


def save_history() -> None:
    global save_pending
    save_pending = False
    with open(history_path(), "w") as f:
        json.dump(entries_by_project_key, f)


def schedule_save() -> None:
    """Coalesce saves, `on_activated` fires on every tab switch."""
    global save_pending
    if not save_pending:
        save_pending = True
        sublime.set_timeout(save_history, SAVE_DELAY_MS)


def project_key(window: sublime.Window) -> str | None:
    return window.project_file_name() or "|".join(window.folders()) or None


def add_entry(key: str, file_name: str) -> None:
    entries = [e for e in entries_by_project_key.get(key, []) if e["file_name"] != file_name]
    entries.insert(0, {"file_name": file_name, "timestamp_s": int(time.time())})
    entries_by_project_key[key] = entries[:MAX_ENTRIES]


def record_view(view: sublime.View) -> None:
    file_name = view.file_name()
    sheet = view.sheet()
    window = view.window()
    # Skip transient views, e.g. previews from this plugin or from Goto Anything
    if panel_open or not file_name or not sheet or sheet.is_transient() or not window:
        return

    add_entry(GLOBAL_KEY, file_name)
    if key := project_key(window):
        add_entry(key, file_name)
    schedule_save()


def approximate_age(timestamp_s: int) -> str:
    age_s = max(0, int(time.time()) - timestamp_s)
    for unit, unit_s in (("y", 365 * 86400), ("mo", 30 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if age_s >= unit_s:
            return f"{age_s // unit_s}{unit} ago"
    return "just now"


class FileHistoryListener(sublime_plugin.EventListener):
    def on_activated(self, view: sublime.View) -> None:
        record_view(view)

    def on_pre_close(self, view: sublime.View) -> None:
        record_view(view)


class OpenRecentlyClosedFileCommand(sublime_plugin.WindowCommand):
    def run(self, current_project_only: bool = True) -> None:
        # Windows without a project or folders fall back to global history
        key = (project_key(self.window) if current_project_only else None) or GLOBAL_KEY

        entries = entries_by_project_key.get(key, [])
        existing = [e for e in entries if os.path.exists(e["file_name"])]
        if len(existing) < len(entries):
            entries_by_project_key[key] = existing
            schedule_save()

        self.calling_view = self.window.active_view()
        active_file_name = self.calling_view.file_name() if self.calling_view else None
        self.entries = [e for e in existing if e["file_name"] != active_file_name]
        if not self.entries:
            self.window.status_message("No file history")
            return

        home = os.path.expanduser("~")
        items: list[sublime.QuickPanelItem] = []
        for entry in self.entries:
            dir_name = os.path.dirname(entry["file_name"])
            if dir_name.startswith(home):
                dir_name = "~" + dir_name[len(home) :]
            items.append(
                sublime.QuickPanelItem(
                    trigger=os.path.basename(entry["file_name"]),
                    details=dir_name,
                    annotation=approximate_age(entry["timestamp_s"]),
                )
            )
        global panel_open
        panel_open = True
        self.window.show_quick_panel(items, self.on_done, on_highlight=self.on_highlight)

    def on_highlight(self, index: int) -> None:
        self.window.open_file(self.entries[index]["file_name"], sublime.TRANSIENT | sublime.FORCE_GROUP)

    def on_done(self, index: int) -> None:
        global panel_open
        panel_open = False
        if sheet := self.window.transient_sheet_in_group(self.window.active_group()):
            sheet.close()
        if index < 0:  # e.g. user presses escape
            if self.calling_view and self.calling_view.is_valid():
                self.window.focus_view(self.calling_view)
            return
        # Focuses the file if it's already open in any group
        self.window.open_file(self.entries[index]["file_name"])


class ResetFileHistoryCommand(sublime_plugin.WindowCommand):
    def run(self) -> None:
        if sublime.ok_cancel_dialog("Delete all file history?", "Delete"):
            entries_by_project_key.clear()
            save_history()


def plugin_loaded() -> None:
    load_history()
