"""
Inserts the current date ± some number of days, in one of several formats.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import sublime_plugin

# (label, strftime format), the first one is the default
FORMATS = [
    ("Wkdy YYYY-MM-DD", "%a %Y-%m-%d"),
    ("Wkdy MM/DD/YY", "%a %D"),
    ("Weekday mth dd, YYYY", "%A %b %-d, %Y"),
    ("Month dd, YYYY", "%B %-d, %Y"),
    ("mth dd, YYYY", "%b %-d, %Y"),
]


class PromptDateDiffFmtCommand(sublime_plugin.WindowCommand):
    def run(self):
        self.window.show_quick_panel([label for label, _ in FORMATS], self.on_done)

    def on_done(self, index: int):
        if index < 0:  # e.g. user presses escape
            return
        self.window.run_command("prompt_date_diff_days", {"fmt": FORMATS[index][1]})


class PromptDateDiffDaysCommand(sublime_plugin.WindowCommand):
    def run(self, fmt: str | None = None):
        self.fmt = fmt
        self.window.show_input_panel("Days:", "", self.on_done, None, None)

    def on_done(self, text: str):
        try:
            days = int(text)
        except ValueError:
            return
        if view := self.window.active_view():
            view.run_command("date_diff", {"fmt": self.fmt, "days": days})


class DateDiffCommand(sublime_plugin.TextCommand):
    def run(self, edit, fmt: str | None = None, days: int = 0):
        dt = datetime.now() + timedelta(days=days)
        text = dt.strftime(fmt or FORMATS[0][1])
        for region in self.view.sel():
            self.view.insert(edit, region.begin(), text)
