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


def test_diff_macro_readonly_omits_comment_controls() -> None:
    env = build_jinja_env()
    editable = env.from_string('{% import "partials/_diff.html" as d %}{{ d.render(t, repo="wintermute") }}').render(
        t=GIT_DIFF
    )
    readonly = env.from_string(
        '{% import "partials/_diff.html" as d %}{{ d.render(t, repo="wintermute", readonly=True) }}'
    ).render(t=GIT_DIFF)
    assert 'data-diff-line="1"' in editable
    assert "data-add-diff-comment" in editable
    assert 'class="wm-dl-add"' in readonly
    assert 'data-diff-line="1"' not in readonly
    assert "data-add-diff-comment" not in readonly


def test_plan_review_js_behavior() -> None:
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    assert node is not None, "node is required to execute mission_control.js"
    js_path = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "adapters"
        / "inbound"
        / "web"
        / "static"
        / "js"
        / "mission_control.js"
    )
    script = r"""
const fs = require("fs");
const vm = require("vm");

function makeNode(tag, attrs = {}, text = "") {
  const node = {
    tagName: tag.toUpperCase(),
    id: attrs.id || "",
    className: "",
    dataset: {},
    attrs: { ...attrs },
    children: [],
    parentElement: null,
    textContent: text,
    value: "",
    hidden: false,
    disabled: false,
    classList: {
      add(c) {
        const s = new Set((node.className || "").split(/\s+/).filter(Boolean));
        s.add(c);
        node.className = Array.from(s).join(" ");
      },
      contains(c) {
        return (node.className || "").split(/\s+/).includes(c);
      },
    },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "id") this.id = String(v);
    },
    getAttribute(k) { return this.attrs[k] ?? null; },
    append(...els) {
      els.forEach((el) => { el.parentElement = node; node.children.push(el); });
    },
    appendChild(el) { el.parentElement = node; node.children.push(el); return el; },
    insertAdjacentElement(pos, el) {
      if (pos === "afterend" && node.parentElement) {
        const arr = node.parentElement.children;
        const idx = arr.indexOf(node);
        el.parentElement = node.parentElement;
        arr.splice(idx + 1, 0, el);
      }
    },
    get nextElementSibling() {
      if (!node.parentElement) return null;
      const arr = node.parentElement.children;
      const idx = arr.indexOf(node);
      return idx >= 0 ? arr[idx + 1] || null : null;
    },
    remove() {
      if (!node.parentElement) return;
      const arr = node.parentElement.children;
      const idx = arr.indexOf(node);
      if (idx >= 0) arr.splice(idx, 1);
      node.parentElement = null;
    },
    matches(sel) {
      if (sel === "li > p") return node.tagName === "P" && node.parentElement && node.parentElement.tagName === "LI";
      return false;
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (cur) => {
        for (const ch of cur.children || []) {
          if (sel === "h2, h3, p, li, pre" && ["H2", "H3", "P", "LI", "PRE"].includes(ch.tagName)) out.push(ch);
          else if (sel === ".wm-pr-saved" && ch.classList.contains("wm-pr-saved")) out.push(ch);
          walk(ch);
        }
      };
      walk(node);
      return out;
    },
    querySelector() { return null; },
    addEventListener() {},
  };
  return node;
}

const planRoot = makeNode("div", { id: "wm-plan-review-content", "data-plan-review": "sess_plan_1" });
const h2 = makeNode("h2", {}, "Architecture");
const p1 = makeNode("p", {}, "Update templates.");
const li = makeNode("li", {}, "Add inline comments");
const nestedP = makeNode("p", {}, "Nested paragraph inside li");
li.appendChild(nestedP);
planRoot.append(h2, p1, li);

const countBadge = makeNode("span", { id: "wm-pr-count" });
const bar = makeNode("div", { id: "wm-plan-review-bar" });
const barCount = makeNode("strong", { id: "wm-pr-bar-count" });
const orphansEl = makeNode("div", { id: "wm-pr-orphans" });
const hintEl = makeNode("span", { id: "wm-pr-submit-hint" });
const noteEl = makeNode("textarea", { id: "wm-pr-note" });
noteEl.value = "Please also add tests.";

const byId = {
  "wm-plan-review-content": planRoot,
  "diff-review-panel": planRoot,
  "wm-pr-count": countBadge,
  "wm-plan-review-bar": bar,
  "wm-pr-bar-count": barCount,
  "wm-pr-orphans": orphansEl,
  "wm-pr-submit-hint": hintEl,
  "wm-pr-note": noteEl,
};

const store = {};
const fetches = [];
const dispatched = [];
const listeners = {};
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  Promise,
  URLSearchParams,
  CustomEvent: function (type, init) { this.type = type; this.detail = init && init.detail; },
  HTMLButtonElement: function () {},
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  location: { search: "", pathname: "/sessions/sess_plan_1" },
  navigator: {},
  htmx: { ajax: () => Promise.resolve(), trigger() {} },
  fetch: async (url, opts) => {
    fetches.push({ url, opts });
    return { ok: true, status: 200, json: async () => ({}) };
  },
  window: null,
  document: {
    hidden: false,
    readyState: "complete",
    activeElement: null,
    body: makeNode("body"),
    cookie: "wintermute_csrf=tok123",
    createElement: (tag) => makeNode(tag),
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatchEvent(evt) { dispatched.push(evt.type); },
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById: (id) => byId[id] || null,
  },
};
sandbox.window = sandbox;
sandbox.window.dispatchEvent = (evt) => dispatched.push(evt.type);
sandbox.window.addEventListener = () => {};

vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const PR = sandbox.window.wm.PlanReview;

const blocks = PR.blocks(planRoot);
const enhancedButtons = blocks.map((b) => b.children.some((ch) => ch.getAttribute("data-add-plan-comment") === "1"));

PR.save("sess_plan_1", [
  { id: "pc_1", blockIdx: 1, tag: "p", quote: "Update templates.", body: "Clarify template paths" },
]);
PR.hydrate();

const savedAfterAdd = JSON.parse(store["wm:plan-comments:sess_plan_1"]);
const md = PR.formatMarkdown(savedAfterAdd, noteEl.value);
const badgeText = countBadge.textContent;
const badgeHidden = countBadge.hidden;
const barHidden = bar.hidden;
const barCountText = barCount.textContent;

(async () => {
  await PR.submit(null);
  console.log(JSON.stringify({
    blockCount: blocks.length,
    enhancedButtons,
    badgeText,
    badgeHidden,
    barHidden,
    barCountText,
    badgeHiddenAfterSubmit: countBadge.hidden,
    barHiddenAfterSubmit: bar.hidden,
    md,
    fetches,
    clearedAfterSubmit: !("wm:plan-comments:sess_plan_1" in store),
    noteAfterSubmit: noteEl.value,
    dispatched,
  }));
})();
"""
    proc = subprocess.run(
        [node, "-e", script, str(js_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["blockCount"] == 3  # h2, p, li (excluding li > p)
    assert res["enhancedButtons"] == [True, True, True]
    assert res["badgeText"] == "1 comment queued"
    assert res["badgeHidden"] is False
    assert res["barHidden"] is False
    assert res["barCountText"] == "1 comment"
    assert res["badgeHiddenAfterSubmit"] is True
    assert res["barHiddenAfterSubmit"] is True
    assert "> Update templates." in res["md"]
    assert "Clarify template paths" in res["md"]
    assert "### General feedback" in res["md"]
    assert "Please also add tests." in res["md"]
    assert len(res["fetches"]) == 1
    assert res["fetches"][0]["url"] == "/api/sessions/sess_plan_1/plan/request-changes"
    body = json.loads(res["fetches"][0]["opts"]["body"])
    assert body["feedback"] == res["md"]
    assert res["clearedAfterSubmit"] is True
    assert res["noteAfterSubmit"] == ""
    assert "wm:close-review" in res["dispatched"]
