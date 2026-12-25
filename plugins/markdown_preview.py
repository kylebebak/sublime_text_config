"""
Preview Markdown mermaid diagrams and tables in the current buffer as phantoms. Mermaid and tables are, for me, the commonly use markdown features in which the delta between the plain text and what's rendered is biggest.

Commands:
  markdown_preview_render   Render mermaid fences (PNG via mmdc) and pipe tables (box-drawing text)
  markdown_preview_auto     Same, and re-render (debounced) on every edit
  markdown_preview_remove   Remove all phantoms and stop auto render

Mermaid PNGs are cached in MERMAID_CACHE_DIR as <md5 of block text>.png. db.json tracks last use per hash so the cache can be
pruned to MERMAID_MAX_FILES (least recently used first). Tables are cheap to render, so they are not cached.

Tables wrap cells to the buffer's wrap width (phantoms are clipped there, not scrollable).
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import sublime
import sublime_plugin

# Stable fnm "default" alias; the per-shell multishell path changes every session.
MMDC_PATH = os.path.expanduser("~/.local/share/fnm/aliases/default/bin/mmdc")
MERMAID_CACHE_DIR = os.path.join(tempfile.gettempdir(), "sublime_mermaid")
MERMAID_DB_PATH = os.path.join(MERMAID_CACHE_DIR, "db.json")
MERMAID_MAX_FILES = 32
MERMAID_RENDER_SCALE = 2  # mmdc pixel scale; images are displayed at 1/MERMAID_RENDER_SCALE
MMDC_TIMEOUT = 60
MERMAID_MAX_WORKERS = 4  # concurrent mmdc processes (each launches its own Chrome)
MERMAID_PHANTOM_KEY = "mermaid_preview"
TABLE_PHANTOM_KEY = "markdown_preview_table"
MIN_COLUMN_WIDTH = 4
TABLE_MARGIN = 2  # characters of the wrap width lost to the phantom's left inset
DEBOUNCE_MS = 400

FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})\s*mermaid\b.*$")
db_lock = threading.Lock()


def find_blocks(view: sublime.View) -> list[tuple[str, int]]:
    """Return [(code, end_point)] for each closed mermaid fence.

    end_point is the end of the closing fence line (where the phantom goes).
    """
    blocks: list[tuple[str, int]] = []
    lines = view.lines(sublime.Region(0, view.size()))
    i = 0
    while i < len(lines):
        m = FENCE_OPEN.match(view.substr(lines[i]))
        if not m:
            i += 1
            continue
        fence = m.group(1)
        closer = re.compile(r"^\s*" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$")
        j = i + 1
        while j < len(lines) and not closer.match(view.substr(lines[j])):
            j += 1
        if j >= len(lines):
            break  # unclosed fence
        code = "\n".join(view.substr(lines[k]) for k in range(i + 1, j))
        if code.strip():
            blocks.append((code, lines[j].end()))
        i = j + 1
    return blocks


def load_db() -> dict[str, float]:
    """Map of md5 hash -> last used unix timestamp."""
    try:
        with open(MERMAID_DB_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_db(db: dict[str, float]) -> None:
    tmp = MERMAID_DB_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(db, f)
    os.replace(tmp, MERMAID_DB_PATH)


def touch_and_prune(hashes: set[str]) -> None:
    """Mark hashes as used now, then evict least recently used beyond MERMAID_MAX_FILES."""
    with db_lock:
        db = load_db()
        now = time.time()
        for h in hashes:
            db[h] = now
        # Drop entries whose file vanished.
        db = {h: t for h, t in db.items() if os.path.exists(png_path(h))}
        for h, _ in sorted(db.items(), key=lambda kv: kv[1])[: max(0, len(db) - MERMAID_MAX_FILES)]:
            try:
                os.remove(png_path(h))
            except OSError:
                pass
            del db[h]
        save_db(db)


def png_path(h: str) -> str:
    return os.path.join(MERMAID_CACHE_DIR, h + ".png")


def png_size(path: str) -> tuple[int, int]:
    """Read (width, height) from the PNG IHDR chunk."""
    with open(path, "rb") as f:
        head = f.read(24)
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def render(code: str, h: str) -> str | None:
    """Render code to the cached PNG if needed. Returns an error string or None."""
    out = png_path(h)
    if os.path.exists(out):
        return None
    # Unique temp names: overlapping refreshes may render the same block at once.
    token = uuid.uuid4().hex
    src = os.path.join(MERMAID_CACHE_DIR, f"{h}.{token}.mmd")
    tmp_out = os.path.join(MERMAID_CACHE_DIR, f"{h}.{token}.part.png")
    with open(src, "w") as f:
        f.write(code)
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(MMDC_PATH) + os.pathsep + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [MMDC_PATH, "-i", src, "-o", tmp_out, "-b", "white", "-s", str(MERMAID_RENDER_SCALE), "-q"],
            capture_output=True,
            check=False,
            text=True,
            timeout=MMDC_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    finally:
        try:
            os.remove(src)
        except OSError:
            pass
    if proc.returncode != 0 or not os.path.exists(tmp_out):
        return (proc.stderr or proc.stdout or "mmdc failed").strip()
    os.replace(tmp_out, out)  # atomic: Sublime never sees a half-written PNG
    return None


@lru_cache(maxsize=MERMAID_MAX_FILES)
def img_tag(h: str) -> str:
    """<img> with the PNG inlined as a data URI (file contents are immutable per hash)."""
    path = png_path(h)
    w, ht = png_size(path)
    with open(path, "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")
    return f'<img src="data:image/png;base64,{data}" width="{w // MERMAID_RENDER_SCALE}" height="{ht // MERMAID_RENDER_SCALE}">'


def phantom_html(h: str, error: str | None) -> str:
    if error:
        return '<body id="mermaid-preview"><div style="color:red">mermaid error: {}</div></body>'.format(
            html.escape(error[:500]).replace("\n", "<br>")
        )
    return f'<body id="mermaid-preview">{img_tag(h)}</body>'


def worker(view: sublime.View, blocks: list[tuple[str, int]]) -> None:
    os.makedirs(MERMAID_CACHE_DIR, exist_ok=True)
    hashed = [(hashlib.md5(code.encode("utf-8")).hexdigest(), code, point) for code, point in blocks]
    # Identical blocks share a hash; render each unique one once, in parallel.
    unique = {h: code for h, code, _ in hashed}
    with ThreadPoolExecutor(max_workers=MERMAID_MAX_WORKERS) as pool:
        errors = dict(zip(unique, pool.map(render, unique.values(), unique.keys())))
    results: list[tuple[str, int, str | None]] = [(h, point, errors[h]) for h, _, point in hashed]
    touch_and_prune({h for h, _, err in results if not err})

    def apply() -> None:
        if not view.is_valid():
            return
        view.erase_phantoms(MERMAID_PHANTOM_KEY)
        for h, point, err in results:
            view.add_phantom(
                MERMAID_PHANTOM_KEY,
                sublime.Region(point, point),
                phantom_html(h, err),
                sublime.LAYOUT_BLOCK,
            )

    sublime.set_timeout(apply, 0)


# --- Tables ------------------------------------------------------------------
# Pipe tables are drawn as box-drawing text in a monospace phantom (minihtml has no
# <table>). Columns are padded with &nbsp; so they align in the editor font.

FENCE_ANY = re.compile(r"^\s*(`{3,}|~{3,})")
SEP_CELL = re.compile(r"\s*:?-+:?\s*")
INLINE = re.compile(
    r"(?P<code>(?P<tick>`+).+?(?P=tick))"
    r"|\[(?P<link>[^\]]+)\]\([^)]*\)"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|__(?P<bold2>.+?)__"
    r"|\*(?P<ital>[^*]+?)\*"
    r"|(?<!\w)_(?P<ital2>[^_]+?)_(?!\w)"
)
STYLE_CLASS = {"code": "c", "link": "l"}
TABLE_CSS = (
    "<style>.b{color:color(var(--foreground) alpha(0.35))}.c{color:var(--orangish)}.l{color:var(--bluish)}</style>"
)

Pairs = list  # list[tuple[str, str]]: (char, style); style is "", "code", "link", "b" or "i"


def split_row(line: str) -> list[str]:
    """Split a table row on unescaped pipes, dropping the outer pipes."""
    s = line.strip()
    s = s.removeprefix("|")
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells = re.split(r"(?<!\\)\|", s)
    return [c.strip().replace("\\|", "|") for c in cells]


def is_separator(line: str, columns: int) -> bool:
    if "|" not in line:
        return False
    cells = split_row(line)
    return len(cells) == columns and all(SEP_CELL.fullmatch(c) for c in cells)


def find_tables(view: sublime.View) -> list[tuple[list[str], int]]:
    """Return [(row_lines, end_point)] for each pipe table outside code fences."""
    lines = view.lines(sublime.Region(0, view.size()))
    texts = [view.substr(r) for r in lines]
    tables: list[tuple[list[str], int]] = []
    fence: tuple[str, int] | None = None
    i = 0
    while i < len(lines):
        text = texts[i]
        m = FENCE_ANY.match(text)
        if fence:
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= fence[1]
                and not text.strip()[len(m.group(1)) :].strip()
            ):
                fence = None
            i += 1
            continue
        if m:
            fence = (m.group(1)[0], len(m.group(1)))
            i += 1
            continue
        if "|" in text and i + 1 < len(lines) and is_separator(texts[i + 1], len(split_row(text))):
            j = i + 2
            while j < len(lines) and texts[j].strip() and "|" in texts[j]:
                j += 1
            tables.append((texts[i:j], lines[j - 1].end()))
            i = j
            continue
        i += 1
    return tables


def inline_pairs(text: str) -> Pairs:
    """Parse inline markdown into (char, style) pairs. Backticks stay visible; other markers go."""
    out: Pairs = []
    pos = 0
    for m in INLINE.finditer(text):
        out += [(c, "") for c in text[pos : m.start()]]
        pos = m.end()
        if m.group("code") is not None:
            out += [(c, "code") for c in m.group("code")]
        elif m.group("link") is not None:
            out += [(c, "link") for c in m.group("link")]
        else:
            body = m.group("bold") or m.group("bold2")
            if body is not None:
                out += [(c, "b") for c in body]
            else:
                out += [(c, "i") for c in (m.group("ital") or m.group("ital2"))]
    out += [(c, "") for c in text[pos:]]
    return out


def wrap_pairs(pairs: Pairs, width: int) -> list[Pairs]:
    """Greedy word wrap; words longer than width are split."""
    words: list[Pairs] = []
    cur: Pairs = []
    for p in pairs:
        if p[0] == " ":
            if cur:
                words.append(cur)
                cur = []
        else:
            cur.append(p)
    if cur:
        words.append(cur)
    lines: list[Pairs] = []
    line: Pairs = []
    for w in words:
        while len(w) > width:
            if line:
                lines.append(line)
                line = []
            lines.append(w[:width])
            w = w[width:]
        if not line:
            line = list(w)
        elif len(line) + 1 + len(w) <= width:
            line += [(" ", line[-1][1] if line[-1][1] == w[0][1] else "")] + w
        else:
            lines.append(line)
            line = list(w)
    if line:
        lines.append(line)
    return lines or [[]]


def cell_lines(paragraphs: list[Pairs], width: int) -> list[Pairs]:
    return [ln for para in paragraphs for ln in wrap_pairs(para, width)]


def pairs_html(pairs: Pairs, bold: bool) -> str:
    out = []
    i = 0
    while i < len(pairs):
        style = pairs[i][1]
        j = i
        while j < len(pairs) and pairs[j][1] == style:
            j += 1
        text = html.escape("".join(c for c, _ in pairs[i:j])).replace(" ", "&nbsp;")
        if style in STYLE_CLASS:
            text = f'<span class="{STYLE_CLASS[style]}">{text}</span>'
        if bold or style == "b":
            text = f"<b>{text}</b>"
        if style == "i":
            text = f"<i>{text}</i>"
        out.append(text)
        i = j
    return "".join(out)


def border(left: str, mid: str, right: str, widths: list[int]) -> str:
    return '<div><span class="b">' + left + mid.join("─" * (w + 2) for w in widths) + right + "</span></div>"


def table_html(rows_text: list[str], wrap_width: int) -> str:
    """Build the phantom body for one table. wrap_width 0 means never wrap."""
    header = split_row(rows_text[0])
    n = len(header)
    aligns = []
    for c in split_row(rows_text[1]):
        c = c.strip()
        aligns.append("center" if c.startswith(":") and c.endswith(":") else "right" if c.endswith(":") else "left")
    body = [(split_row(r) + [""] * n)[:n] for r in rows_text[2:]]
    # cells[r][c] is a list of paragraphs (split on <br>), each a list of pairs
    cells = [[[inline_pairs(p) for p in re.split(r"<br\s*/?>", c)] for c in row] for row in [header] + body]

    widths = [max(1, max(len(ln) for row in cells for ln in cell_lines(row[c], 10**9))) for c in range(n)]
    if wrap_width > 0:
        overhead = 3 * n + 1
        while sum(widths) + overhead > wrap_width and max(widths) > MIN_COLUMN_WIDTH:
            widths[widths.index(max(widths))] -= 1

    wrapped = [[cell_lines(row[c], widths[c]) for c in range(n)] for row in cells]
    multiline = any(len(cell) > 1 for row in wrapped for cell in row)

    out = [border("┌", "┬", "┐", widths)]
    for r, row in enumerate(wrapped):
        height = max(len(cell) for cell in row)
        for k in range(height):
            parts = []
            for c, cell in enumerate(row):
                ln = cell[k] if k < len(cell) else []
                pad = widths[c] - len(ln)
                left = pad if aligns[c] == "right" else pad // 2 if aligns[c] == "center" else 0
                parts.append("&nbsp;" * (left + 1) + pairs_html(ln, bold=(r == 0)) + "&nbsp;" * (pad - left + 1))
            sep = '<span class="b">│</span>'
            out.append("<div>" + sep + sep.join(parts) + sep + "</div>")
        if r == 0 or multiline and r < len(wrapped) - 1:
            out.append(border("├", "┼", "┤", widths))
    out.append(border("└", "┴", "┘", widths))
    return '<body id="markdown-preview-table">' + TABLE_CSS + "".join(out) + "</body>"


def table_wrap_limit(view: sublime.View) -> int:
    """Max table width in characters; 0 means never wrap.

    Phantoms are clipped at the wrap column when word wrap is on, so tables must fit in it.
    Without word wrap the view scrolls horizontally, so tables can be as wide as they like.
    """
    settings = view.settings()
    if not settings.get("word_wrap"):
        return 0
    width = settings.get("wrap_width") or 0  # 0: wrap at the viewport edge
    if width <= 0:
        width = view.viewport_extent()[0] / view.em_width()
    return max(int(width) - TABLE_MARGIN, MIN_COLUMN_WIDTH)


def render_tables(view: sublime.View) -> list[tuple[str, int]]:
    """[(phantom html, point)] for every table in the view."""
    limit = table_wrap_limit(view)
    return [(table_html(lines, limit), point) for lines, point in find_tables(view)]


def show_tables(view: sublime.View, tables: list[tuple[str, int]], change_count: int) -> None:
    """Main thread. Drops results computed from an older buffer (a newer refresh follows)."""
    if not view.is_valid() or view.change_count() != change_count:
        return
    vid = view.id()
    if last_tables.get(vid) == tables:
        return  # nothing visible changed; existing phantoms track their text
    last_tables[vid] = tables
    view.erase_phantoms(TABLE_PHANTOM_KEY)
    for body, point in tables:
        view.add_phantom(TABLE_PHANTOM_KEY, sublime.Region(point, point), body, sublime.LAYOUT_BLOCK)


class MarkdownPreviewRenderCommand(sublime_plugin.TextCommand):
    def run(self, edit: sublime.Edit) -> None:
        blocks = find_blocks(self.view)
        tables = render_tables(self.view)
        if not blocks and not tables:
            sublime.status_message("Markdown preview: no mermaid blocks or tables found")
            return
        show_tables(self.view, tables, self.view.change_count())
        if blocks:
            sublime.status_message(f"Markdown preview: rendering {len(blocks)} diagram(s)...")
            threading.Thread(target=worker, args=(self.view, blocks), daemon=True).start()


class MarkdownPreviewRemoveCommand(sublime_plugin.TextCommand):
    def run(self, edit: sublime.Edit) -> None:
        disable_auto(self.view.id())
        self.view.erase_phantoms(MERMAID_PHANTOM_KEY)
        self.view.erase_phantoms(TABLE_PHANTOM_KEY)


# --- Auto render -------------------------------------------------------------
# Re-renders (debounced) on every edit. Stateless: each refresh just runs mmdc for
# blocks that aren't cached yet.

auto_views: set[int] = set()  # view ids with auto render on
generations: dict[int, int] = {}  # bumped per refresh; stale results are dropped
debounce_tokens: dict[int, int] = {}
last_good: dict[int, list[str | None]] = {}  # per block index, last hash that rendered
last_applied: dict[int, list[tuple[str | None, str | None]]] = {}  # (hash, error) signature
last_tables: dict[int, list[tuple[str, int]]] = {}  # (html, point) per table as last shown


def block_hash(code: str) -> str:
    return hashlib.md5(code.encode("utf-8")).hexdigest()


def disable_auto(view_id: int) -> None:
    auto_views.discard(view_id)
    generations[view_id] = generations.get(view_id, 0) + 1  # drop in-flight results
    debounce_tokens.pop(view_id, None)
    last_good.pop(view_id, None)
    last_applied.pop(view_id, None)
    last_tables.pop(view_id, None)


def auto_phantom_html(h: str | None, error: str | None) -> str:
    """Image (if any) plus error text (if any), so a bad edit keeps the last good image."""
    parts = []
    if h:
        parts.append(img_tag(h))
    if error:
        parts.append(
            '<div style="color:red">mermaid error: {}</div>'.format(html.escape(error[:500]).replace("\n", "<br>"))
        )
    return '<body id="mermaid-preview">' + "".join(parts) + "</body>"


def apply_auto(
    view: sublime.View,
    gen: int,
    results: list[tuple[str | None, str | None, str]],
    good: list[str | None],
) -> None:
    """Main thread. results: (hash to display, error, hash of the block text) per block."""
    vid = view.id()
    if not view.is_valid() or vid not in auto_views or generations.get(vid) != gen:
        return
    # Results were computed from an earlier snapshot of the buffer. If it has changed since,
    # the points are stale; drop them (the debounced refresh for that edit follows).
    current = find_blocks(view)
    if [block_hash(code) for code, _ in current] != [bh for _, _, bh in results]:
        return
    last_good[vid] = good
    signature = [(h, err) for h, err, _ in results]
    if last_applied.get(vid) == signature:
        return  # nothing visible changed; existing phantoms track their text
    last_applied[vid] = signature
    view.erase_phantoms(MERMAID_PHANTOM_KEY)  # shared with the one-off render, so no duplicates
    for (h, err, _), (_, point) in zip(results, current):
        view.add_phantom(
            MERMAID_PHANTOM_KEY,
            sublime.Region(point, point),
            auto_phantom_html(h, err),
            sublime.LAYOUT_BLOCK,
        )


def render_and_apply(
    view: sublime.View,
    gen: int,
    blocks: list[tuple[str, int]],
    previous: list[str | None],
) -> None:
    """Background thread: render uncached blocks in parallel, then apply (latest wins)."""
    os.makedirs(MERMAID_CACHE_DIR, exist_ok=True)
    hashed = [(block_hash(code), code) for code, _ in blocks]
    unique = {h: code for h, code in hashed}
    with ThreadPoolExecutor(max_workers=MERMAID_MAX_WORKERS) as pool:
        errors = dict(zip(unique, pool.map(render, unique.values(), unique.keys())))

    results: list[tuple[str | None, str | None, str]] = []
    good: list[str | None] = []
    for i, (h, _) in enumerate(hashed):
        err = errors[h]
        old = previous[i] if i < len(previous) else None
        if err is None:
            shown = h
        else:  # keep the last good image for this block while showing the error
            shown = old if old and os.path.exists(png_path(old)) else None
        results.append((shown, err, h))
        good.append(h if err is None else old)
    touch_and_prune({h for h, err in errors.items() if not err})
    sublime.set_timeout(lambda: apply_auto(view, gen, results, good), 0)


def refresh(view: sublime.View) -> None:
    vid = view.id()
    gen = generations.get(vid, 0) + 1
    generations[vid] = gen
    cc = view.change_count()
    tables = render_tables(view)
    sublime.set_timeout(lambda: vid in auto_views and show_tables(view, tables, cc), 0)
    blocks = find_blocks(view)
    previous = last_good.get(vid, [])
    threading.Thread(target=render_and_apply, args=(view, gen, blocks, previous), daemon=True).start()


class MarkdownPreviewAutoCommand(sublime_plugin.TextCommand):
    def run(self, edit: sublime.Edit) -> None:
        auto_views.add(self.view.id())
        refresh(self.view)


class MarkdownPreviewAutoListener(sublime_plugin.EventListener):
    def on_modified_async(self, view: sublime.View) -> None:
        vid = view.id()
        if vid not in auto_views:
            return
        token = debounce_tokens.get(vid, 0) + 1
        debounce_tokens[vid] = token

        def fire() -> None:
            if debounce_tokens.get(vid) == token and vid in auto_views and view.is_valid():
                refresh(view)

        sublime.set_timeout_async(fire, DEBOUNCE_MS)

    def on_pre_close(self, view: sublime.View) -> None:
        disable_auto(view.id())
