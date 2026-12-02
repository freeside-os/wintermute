"""Safe Markdown and unified-diff rendering helpers for Mission Control templates."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup, escape
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.util import ClassNotFound

# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

_CODE_FORMATTER = HtmlFormatter(nowrap=True)


def _highlight_code(code: str, lang: str, _attrs: str) -> str:
    """Pygments highlighter for fenced blocks; falls back to escaped plain text."""
    if not lang:
        return ""  # markdown-it escapes + wraps the raw block itself
    try:
        lexer = get_lexer_by_name(lang.strip().split()[0], stripnl=False)
    except ClassNotFound:
        return ""
    return highlight(code, lexer, _CODE_FORMATTER)


@lru_cache(maxsize=1)
def _markdown() -> MarkdownIt:
    # Raw HTML is disabled: agent/user text is untrusted. markdown-it's default
    # link validator already rejects javascript:/vbscript:/file:/data: URLs.
    md = MarkdownIt("commonmark", {"html": False, "breaks": True, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.options["highlight"] = _highlight_code
    return md


def render_markdown(value: Any) -> Markup:
    """Render untrusted Markdown text to safe HTML."""
    text = str(value or "").strip()
    if not text:
        return Markup("")
    return Markup(_markdown().render(text))


def pygments_css(selector: str = ".wm-md pre", style: str = "monokai") -> str:
    return HtmlFormatter(style=style).get_style_defs(selector)


# ---------------------------------------------------------------------------
# Unified diff parsing
# ---------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_GIT_HEADER_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
MAX_DIFF_LINES_PER_FILE = 1500


@dataclass
class DiffLine:
    kind: str  # add | del | ctx | meta
    text: str
    old: int | None = None
    new: int | None = None


@dataclass
class DiffHunk:
    header: str
    lines: list[DiffLine] = field(default_factory=list)


@dataclass
class DiffFile:
    path: str = ""
    old_path: str = ""
    status: str = "modified"  # added | deleted | renamed | modified | binary
    additions: int = 0
    deletions: int = 0
    hunks: list[DiffHunk] = field(default_factory=list)
    truncated: bool = False

    @property
    def line_count(self) -> int:
        return sum(len(h.lines) for h in self.hunks)


def _strip_prefix(path: str) -> str:
    path = path.strip()
    if path == "/dev/null":
        return ""
    if path[:2] in ("a/", "b/"):
        return path[2:]
    return path


def parse_unified_diff(text: Any) -> list[DiffFile]:
    """Parse `git diff` / unified diff output into files → hunks → numbered lines."""
    files: list[DiffFile] = []
    cur: DiffFile | None = None
    hunk: DiffHunk | None = None
    old_no = new_no = 0
    old_left = new_left = 0  # lines remaining in the current hunk (from its header)

    def start_file() -> DiffFile:
        nonlocal hunk
        f = DiffFile()
        files.append(f)
        hunk = None
        return f

    for raw in str(text or "").splitlines():
        if hunk is not None and old_left <= 0 and new_left <= 0 and not raw.startswith("\\"):
            hunk = None  # hunk exhausted: what follows is a header or the next hunk
        m = _GIT_HEADER_RE.match(raw)
        if m:
            cur = start_file()
            cur.old_path, cur.path = m.group(1), m.group(2)
            continue
        if raw.startswith("--- ") and (hunk is None or cur is None):
            if cur is None or cur.hunks:
                cur = start_file()
            cur.old_path = _strip_prefix(raw[4:]) or cur.old_path
            if raw[4:].strip() == "/dev/null":
                cur.status = "added"
            continue
        if raw.startswith("+++ ") and cur is not None and hunk is None:
            new_path = _strip_prefix(raw[4:])
            if raw[4:].strip() == "/dev/null":
                cur.status = "deleted"
            else:
                cur.path = new_path
            continue
        if cur is not None and hunk is None:
            if raw.startswith("new file mode"):
                cur.status = "added"
                continue
            if raw.startswith("deleted file mode"):
                cur.status = "deleted"
                continue
            if raw.startswith("rename from "):
                cur.status, cur.old_path = "renamed", raw[len("rename from "):]
                continue
            if raw.startswith("rename to "):
                cur.path = raw[len("rename to "):]
                continue
            if raw.startswith("Binary files"):
                cur.status = "binary"
                continue
            if raw.startswith(("index ", "similarity index", "old mode", "new mode")):
                continue
        hm = _HUNK_RE.match(raw)
        if hm:
            if cur is None:
                cur = start_file()
            old_no, new_no = int(hm.group(1)), int(hm.group(3))
            old_left = int(hm.group(2)) if hm.group(2) is not None else 1
            new_left = int(hm.group(4)) if hm.group(4) is not None else 1
            hunk = DiffHunk(header=raw)
            cur.hunks.append(hunk)
            continue
        if cur is None or hunk is None:
            continue  # preamble noise (e.g. commit headers) outside any hunk
        if raw.startswith("\\"):
            if not cur.truncated:
                hunk.lines.append(DiffLine("meta", raw[1:].strip()))
            continue
        if raw.startswith("+"):
            new_left -= 1
        elif raw.startswith("-"):
            old_left -= 1
        else:
            old_left -= 1
            new_left -= 1
        if cur.line_count >= MAX_DIFF_LINES_PER_FILE:
            cur.truncated = True
            if raw.startswith("+"):
                cur.additions += 1
            elif raw.startswith("-"):
                cur.deletions += 1
            continue
        if raw.startswith("+"):
            hunk.lines.append(DiffLine("add", raw[1:], None, new_no))
            new_no += 1
            cur.additions += 1
        elif raw.startswith("-"):
            hunk.lines.append(DiffLine("del", raw[1:], old_no, None))
            old_no += 1
            cur.deletions += 1
        else:
            hunk.lines.append(DiffLine("ctx", raw[1:] if raw.startswith(" ") else raw, old_no, new_no))
            old_no += 1
            new_no += 1

    for f in files:
        if not f.path:
            f.path = f.old_path
        if f.status == "modified" and f.old_path and f.path and f.old_path != f.path:
            f.status = "renamed"
    return files


@lru_cache(maxsize=128)
def _lexer_for_path(path: str) -> Any | None:
    """Resolve a Pygments lexer for a file path with Freeside-specific filename fallbacks."""
    clean = (path or "").strip()
    if not clean:
        return None
    basename = clean.rsplit("/", 1)[-1].lower()
    alias: str | None = None
    if basename == "package.manifest" or basename.endswith(".manifest"):
        alias = "toml"
    elif basename in {"justfile", "package.justfile"} or basename.endswith(".just"):
        alias = "make"
    elif basename in {".env-example", ".env.example"}:
        alias = "ini"
    if alias:
        try:
            return get_lexer_by_name(alias, stripnl=False, ensurenl=False)
        except ClassNotFound:
            return None
    try:
        return get_lexer_for_filename(clean, stripnl=False, ensurenl=False)
    except ClassNotFound:
        return None


def diff_line_html(line: DiffLine, path: str = "") -> Markup:
    """Syntax-highlighted (when lexer matches) and escaped diff line HTML."""
    if not line.text:
        return Markup("&nbsp;")
    if line.kind == "meta" or not path:
        return escape(line.text)
    lexer = _lexer_for_path(path)
    if lexer is None:
        return escape(line.text)
    highlighted = highlight(line.text, lexer, _CODE_FORMATTER).rstrip("\r\n")
    return Markup(highlighted) if highlighted else escape(line.text)
