"""Unit tests for Mission Control Markdown + unified-diff rendering."""

from __future__ import annotations

from app.adapters.inbound.web.markup import parse_unified_diff, render_markdown
from app.adapters.inbound.web.rendering import build_jinja_env

GIT_DIFF = """\
diff --git a/pkg/a.txt b/pkg/a.txt
index 1111111..2222222 100644
--- a/pkg/a.txt
+++ b/pkg/a.txt
@@ -1,3 +1,3 @@ section
 one
-two
+TWO
 three
@@ -10,2 +10,3 @@
 ten
+ten-and-a-half
 eleven
diff --git a/new.md b/new.md
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/new.md
@@ -0,0 +1,2 @@
+# title
+--- looks like a header but is content
\\ No newline at end of file
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/old/name.py b/new/name.py
similarity index 90%
rename from old/name.py
rename to new/name.py
diff --git a/logo.png b/logo.png
Binary files a/logo.png and b/logo.png differ
"""


def test_parse_git_diff_files_and_statuses() -> None:
    files = parse_unified_diff(GIT_DIFF)
    assert [(f.path, f.status) for f in files] == [
        ("pkg/a.txt", "modified"),
        ("new.md", "added"),
        ("gone.txt", "deleted"),
        ("new/name.py", "renamed"),
        ("logo.png", "binary"),
    ]
    a, new, gone, renamed, _ = files
    assert (a.additions, a.deletions) == (2, 1)
    assert len(a.hunks) == 2
    assert [(ln.kind, ln.old, ln.new, ln.text) for ln in a.hunks[0].lines] == [
        ("ctx", 1, 1, "one"),
        ("del", 2, None, "two"),
        ("add", None, 2, "TWO"),
        ("ctx", 3, 3, "three"),
    ]
    assert a.hunks[1].lines[1] == a.hunks[1].lines[1].__class__("add", "ten-and-a-half", None, 11)
    # hunk-length tracking keeps '--- ' content lines inside the hunk
    assert [ln.kind for ln in new.hunks[0].lines] == ["add", "add", "meta"]
    assert new.hunks[0].lines[1].text == "--- looks like a header but is content"
    assert (gone.deletions, gone.path) == (1, "gone.txt")
    assert renamed.old_path == "old/name.py"


def test_parse_plain_multi_file_unified_diff() -> None:
    text = "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-a\n+b\n--- src/b.py\n+++ src/b.py\n@@ -2,0 +3 @@\n+c\n"
    files = parse_unified_diff(text)
    assert [f.path for f in files] == ["foo.py", "src/b.py"]
    assert files[1].hunks[0].lines[0].new == 3


def test_parse_empty_and_garbage() -> None:
    assert parse_unified_diff("") == []
    assert parse_unified_diff(None) == []
    assert parse_unified_diff("just some text\nno hunks") == []


def test_render_markdown_is_safe_and_rich() -> None:
    html = str(
        render_markdown(
            "**bold** <script>alert(1)</script> [x](javascript:alert(1))\n\n"
            "```python\nx = 1\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n~~gone~~"
        )
    )
    assert "<strong>bold</strong>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="javascript:' not in html
    assert '<span class="mi">1</span>' in html  # pygments highlighting
    assert "<table>" in html and "<s>gone</s>" in html
    assert str(render_markdown("")) == ""
    assert str(render_markdown("line1\nline2")).count("<br") == 1  # soft breaks preserved


def test_diff_macro_renders_numbered_rows() -> None:
    env = build_jinja_env()
    out = env.from_string('{% import "partials/_diff.html" as d %}{{ d.render(t) }}').render(t=GIT_DIFF)
    assert 'class="wm-dl-add"' in out and 'class="wm-dl-del"' in out
    assert "@@ -1,3 +1,3 @@ section" in out
    assert "+2" in out and "\u22121" in out
    assert "Binary file changed." in out
    fallback = env.from_string('{% import "partials/_diff.html" as d %}{{ d.render(t) }}').render(t="<b>not a diff</b>")
    assert "&lt;b&gt;not a diff&lt;/b&gt;" in fallback


def test_shortcuts_dialog_and_keybindings_markup() -> None:
    from pathlib import Path

    web_root = Path(__file__).resolve().parents[2] / "app" / "adapters" / "inbound" / "web"
    base_html = (web_root / "templates" / "base.html").read_text(encoding="utf-8")
    assert 'id="wm-shortcuts-dialog"' in base_html
    assert "data-shortcuts-close" in base_html
    for scope in ("Global (all views)", "Session view", "Chat input"):
        assert scope in base_html
    for key in ("<kbd>[</kbd>", "<kbd>?</kbd>", "<kbd>]</kbd>", "<kbd>d</kbd>", "<kbd>Esc</kbd>"):
        assert key in base_html
    assert 'aria-keyshortcuts="["' in base_html

    detail_html = (web_root / "templates" / "sessions" / "detail.html").read_text(encoding="utf-8")
    assert 'x-on:wm:toggle-chat.window="toggleChat()"' in detail_html
    assert 'x-on:wm:toggle-review.window="diffOpen = !diffOpen"' in detail_html
    assert 'aria-keyshortcuts="]"' in detail_html

    header_html = (web_root / "templates" / "partials" / "session_header.html").read_text(encoding="utf-8")
    assert 'aria-keyshortcuts="d"' in header_html

    home_html = (web_root / "templates" / "home.html").read_text(encoding="utf-8")
    for key in ("<kbd>[</kbd>", "<kbd>]</kbd>", "<kbd>d</kbd>", "<kbd>?</kbd>"):
        assert key in home_html

    js = (web_root / "static" / "js" / "mission_control.js").read_text(encoding="utf-8")
    assert "function isEditableTarget(" in js
    assert "const ShortcutsDialog =" in js
    assert 'event.key === "?"' in js
    assert 'event.key === "["' in js
    assert 'event.key === "]"' in js
    assert 'event.key === "d"' in js
    assert 'new CustomEvent("wm:toggle-chat")' in js
    assert 'new CustomEvent("wm:toggle-review")' in js


def test_diff_macro_syntax_highlights_code_and_escapes_html() -> None:
    env = build_jinja_env()
    py_diff = """\
diff --git a/app/example.py b/app/example.py
--- a/app/example.py
+++ b/app/example.py
@@ -1,2 +1,2 @@
-def greet(name):
+def greet(name="<script>alert(1)</script>"):
     return "hi " + name
"""
    out = env.from_string('{% import "partials/_diff.html" as d %}{{ d.render(t) }}').render(t=py_diff)
    assert '<span class="k">def</span>' in out
    assert '<span class="nf">greet</span>' in out
    assert "<script>" not in out
    assert "&lt;script&gt;" in out

    manifest_diff = """\
diff --git a/packages/zlib/package.manifest b/packages/zlib/package.manifest
--- a/packages/zlib/package.manifest
+++ b/packages/zlib/package.manifest
@@ -1 +1 @@
-version = "1.3.0"
+version = "1.3.1"
"""
    manifest_out = env.from_string('{% import "partials/_diff.html" as d %}{{ d.render(t) }}').render(t=manifest_diff)
    assert '<span class="s">' in manifest_out or '<span class="s2">' in manifest_out


def test_new_session_dialog_markup() -> None:
    from pathlib import Path

    web_root = Path(__file__).resolve().parents[2] / "app" / "adapters" / "inbound" / "web"
    sessions_html = (web_root / "templates" / "sessions" / "index.html").read_text(encoding="utf-8")

    # Title is at the top of the form, above #ns-prompt and outside <details class="wm-disclosure">
    title_idx = sessions_html.index('id="ns-title"')
    prompt_idx = sessions_html.index('id="ns-prompt"')
    details_idx = sessions_html.index('<details class="wm-disclosure">')
    assert title_idx < prompt_idx < details_idx
    assert sessions_html.count('id="ns-title"') == 1

    # Compact inline template picker is in the prompt header row and wired to session_template
    assert 'class="wm-prompt-header"' in sessions_html
    assert 'id="ns-session-template"' in sessions_html
    assert 'name="session_template"' in sessions_html
    assert 'x-model="selectedName"' in sessions_html
    assert 'x-on:change="onTemplateChange()"' in sessions_html
    assert "Clear template" in sessions_html
