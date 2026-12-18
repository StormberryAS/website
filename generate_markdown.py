#!/usr/bin/env python3
"""Write a Markdown copy next to every indexable published HTML page.

Why this exists
---------------
AI assistants and agents read Markdown more cleanly than a page full of navigation,
icons and scripts. Each indexable page therefore gets a plain copy beside it:
about.html -> about.md, served at https://stormberry.as/about.md. The HTML page stays the
source of truth; the copy is generated from it and must never be edited by hand.

What it writes
--------------
- <page>.md next to each published <page>.html. The copy holds the page title as H1, a
  short header (page URL, language, a note that the HTML is the source of truth), then
  the text of <main>: headings, paragraphs, lists, links as absolute URLs, and image alt
  text. Navigation, the top bar, menus, the footer, scripts, styles, inline SVG, forms,
  hidden elements, JSON-LD and HTML comments are left out.
- In each page that has a copy: <link rel="alternate" type="text/markdown" href="...md" />
  in the head, placed just before the existing llms.txt alternate link, with the same
  indentation. A page without a copy loses any such link, so no head points to a missing copy.
- In llms.txt and no-llms.txt: " Markdown: <url>.md" at the end of each list line whose
  link is a page with a copy. The description text is never changed.

Pages that get no copy: 404.html, pages marked noindex (availability.html, qr.html; a copy
would be indexable, because GitHub Pages cannot send a noindex header for it), pages with no
<main>, and everything _config.yml excludes or Jekyll ignores (paths that start with "." or "_").

The output is deterministic: the same HTML gives byte-identical Markdown, with no dates.

Jekyll. GitHub Pages turns Markdown files into pages unless _config.yml says
`require_front_matter: true`. With that set, and with no YAML front matter in the copies
(they start with "# "), Jekyll publishes each .md as a static file, byte for byte. Never
remove that setting while these copies exist: about.md would be rendered into about.html.

Usage:  python3 generate_markdown.py [--check] [--quiet]
        --check writes nothing and exits 1 when a copy, a head link or an llms.txt line is
        stale or missing, a page without a copy still links one, a copy is not tracked by
        git (staged counts), or a generated copy has no page any more. Run it before a push.
Standard library only.
"""

from __future__ import annotations

import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent
SITE = "https://stormberry.as"
LLMS_FILES = ["llms.txt", "no-llms.txt"]
SKIP_PAGES = {"404.html"}
SKIP_DIRS = {".git", "node_modules", "__pycache__"}
NOTE = "the HTML page is the source of truth."

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "source", "track", "wbr"}
# Subtrees that never reach the copy.
DROP = {"script", "style", "svg", "math", "noscript", "template", "iframe", "object",
        "video", "audio", "canvas", "nav", "header", "footer", "form", "button", "input",
        "select", "option", "textarea", "label", "dialog", "head", "title", "meta", "link"}
BLOCK = {"address", "article", "aside", "blockquote", "dd", "details", "div", "dl", "dt",
         "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hgroup", "hr", "li",
         "main", "ol", "p", "pre", "section", "summary", "table", "tbody", "thead", "tfoot",
         "tr", "td", "th", "ul", "caption"}
HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.I)
WS = re.compile(r"[ \t\n\r\f]+")


# ---------------------------------------------------------------------------- parsing

class Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None):
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.children = []


class TreeBuilder(HTMLParser):
    """A small, forgiving DOM. Comments and doctypes are dropped on the floor."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        # A block element closes an open <p>; a new <li> closes the open <li>.
        if tag in BLOCK and self.stack[-1].tag == "p":
            self.stack.pop()
        if tag == "li":
            for i in range(len(self.stack) - 1, 0, -1):
                if self.stack[i].tag in ("ul", "ol"):
                    break
                if self.stack[i].tag == "li":
                    del self.stack[i:]
                    break
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse(text):
    builder = TreeBuilder()
    builder.feed(text)
    builder.close()
    return builder.root


def find(node, tag):
    for child in node.children:
        if isinstance(child, Node):
            if child.tag == tag:
                return child
            hit = find(child, tag)
            if hit is not None:
                return hit
    return None


def find_all(node, tag, out=None):
    out = [] if out is None else out
    for child in node.children:
        if isinstance(child, Node):
            if child.tag == tag:
                out.append(child)
            find_all(child, tag, out)
    return out


def raw_text(node):
    parts = []
    for child in node.children:
        parts.append(child if isinstance(child, str) else raw_text(child))
    return "".join(parts)


# -------------------------------------------------------------------------- rendering

def hidden(node):
    a = node.attrs
    return ("hidden" in a or a.get("aria-hidden", "").lower() == "true"
            or bool(HIDDEN_STYLE.search(a.get("style", ""))))


def has_block(node):
    for child in node.children:
        if isinstance(child, Node) and child.tag not in DROP and not hidden(child):
            if child.tag in BLOCK or has_block(child):
                return True
    return False


def escape(text):
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text)


def escape_line_start(line):
    """Stop a paragraph that starts like Markdown syntax from turning into it."""
    m = re.match(r"(\s*)(#{1,6}(?=\s|$)|>|[-+](?=\s)|\d+(?=[.)]\s))", line)
    if not m:
        return line
    lead, mark = m.group(1), m.group(2)
    rest = line[m.end():]
    if mark[0].isdigit():
        return lead + mark + "\\" + rest
    return lead + "\\" + mark + rest


class Renderer:
    def __init__(self, base_url):
        self.base = base_url

    def url(self, href):
        href = href.strip()
        if not href or href.startswith(("javascript:", "data:")):
            return ""
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", href):
            return href                      # https:, mailto:, tel:, nostr:
        return urljoin(self.base, href)

    # Inline content: returns one string with Markdown inline markup.
    def inline(self, node):
        out = []
        for child in node.children:
            if isinstance(child, str):
                out.append(escape(WS.sub(" ", child)))
                continue
            if child.tag in DROP or hidden(child):
                continue
            out.append(self.inline_element(child))
        return "".join(out)

    def inline_element(self, el):
        tag = el.tag
        if tag == "br":
            return "\\\n"
        if tag == "img":
            alt = WS.sub(" ", el.attrs.get("alt", "")).strip()
            src = self.url(el.attrs.get("src", ""))
            return "![%s](%s)" % (escape(alt), src) if alt and src else ""
        if tag == "a":
            return self.link(el)
        inner = self.inline(el)
        if tag in ("strong", "b"):
            return wrap(inner, "**")
        if tag in ("em", "i", "cite"):
            return wrap(inner, "*")
        if tag == "code":
            text = WS.sub(" ", raw_text(el)).strip()
            return "`%s`" % text if text else ""
        if tag in BLOCK:
            return " " + inner + " "
        return inner

    def link(self, el):
        text = self.inline(el)
        if not text.strip():
            text = escape(WS.sub(" ", el.attrs.get("aria-label", "")).strip())
        href = el.attrs.get("href", "")
        cls = el.attrs.get("class", "").split()
        if "protected-email" in cls and el.attrs.get("data-user") and el.attrs.get("data-domain"):
            address = "%s@%s" % (el.attrs["data-user"], el.attrs["data-domain"])
            href = "mailto:" + address
            if not text.strip():
                text = escape(address)
        elif href.strip() == "#":
            return text
        target = self.url(href)
        if not text.strip():
            return ""
        if not target:
            return text
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        return "%s[%s](%s)%s" % (lead, text.strip(), target, trail)

    # Block content: returns a list of Markdown blocks.
    def blocks(self, node, depth=0):
        out, run = [], []

        def flush():
            text = tidy("".join(run))
            run.clear()
            if text:
                out.append(text)

        for child in node.children:
            if isinstance(child, str):
                run.append(escape(WS.sub(" ", child)))
                continue
            if child.tag in DROP or hidden(child):
                continue
            if child.tag in BLOCK:
                flush()
                out.extend(self.block_element(child, depth))
            elif child.tag == "a" and has_block(child):
                flush()
                out.extend(self.block_link(child, depth))
            else:
                run.append(self.inline_element(child))
        flush()
        return out

    def block_link(self, el, depth):
        """A card that is one big link: its blocks, with the link on its first heading."""
        inner = self.blocks(el, depth)
        target = self.url(el.attrs.get("href", ""))
        if not inner or not target:
            return inner
        for i, block in enumerate(inner):
            m = re.match(r"(#{1,6} )(.+)$", block)
            if m:
                inner[i] = "%s[%s](%s)" % (m.group(1), m.group(2), target)
                return inner
        return inner + ["[%s](%s)" % (escape(target), target)]

    def block_element(self, el, depth):
        tag = el.tag
        if re.fullmatch(r"h[1-6]", tag):
            level = min(int(tag[1]) + 1, 6)  # the page title is the only H1
            text = tidy(self.inline(el)).replace("\\\n", " ")
            return ["%s %s" % ("#" * level, text)] if text else []
        if tag == "hr":
            return ["---"]
        if tag in ("ul", "ol"):
            return self.list_block(el, depth, ordered=(tag == "ol"))
        if tag == "blockquote":
            inner = self.blocks(el, depth)
            return ["\n".join(("> " + line).rstrip() for line in "\n\n".join(inner).split("\n"))] if inner else []
        if tag == "pre":
            text = raw_text(el).strip("\n")
            return ["```\n%s\n```" % text] if text.strip() else []
        if tag == "summary":
            text = tidy(self.inline(el))
            return ["**%s**" % text] if text else []
        return self.blocks(el, depth)

    def list_block(self, el, depth, ordered):
        items, n = [], 0
        start = el.attrs.get("start", "1")
        n = int(start) - 1 if start.isdigit() else 0
        for child in el.children:
            if not isinstance(child, Node) or child.tag != "li" or hidden(child):
                continue
            n += 1
            marker = "%d. " % n if ordered else "- "
            body = self.blocks(child, depth + 1)
            if not body:
                continue
            pad = " " * len(marker)
            text = "\n\n".join(body)
            lines = text.split("\n")
            rendered = [marker + lines[0]] + [(pad + line) if line else "" for line in lines[1:]]
            items.append("\n".join(rendered))
        return ["\n".join(items)] if items else []


def wrap(inner, mark):
    core = inner.strip()
    if not core:
        return inner
    lead = inner[: len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()):]
    return "%s%s%s%s%s" % (lead, mark, core, mark, trail)


def tidy(text):
    """Collapse the spaces left by markup and trim each line of a block."""
    lines = []
    for line in text.split("\n"):
        line = re.sub(r" {2,}", " ", line).strip()
        if line.endswith("\\") and not line.endswith("\\\\"):
            line = line[:-1].rstrip() + "\\"
        lines.append(line)
    # Drop hard breaks that end up at the start or end of the block.
    while lines and lines[-1] in ("", "\\"):
        lines.pop()
    while lines and lines[0] in ("", "\\"):
        lines.pop(0)
    if lines and lines[-1].endswith("\\") and not lines[-1].endswith("\\\\"):
        lines[-1] = lines[-1][:-1].rstrip()
    lines = [l for l in lines if l != "\\"]
    if not lines:
        return ""
    lines[0] = escape_line_start(lines[0])
    for i in range(1, len(lines)):
        lines[i] = escape_line_start(lines[i])
    return "\n".join(lines)


# ------------------------------------------------------------------------------ pages

def jekyll_excludes():
    """The exclude list of _config.yml, read the same way the nsite builder reads it."""
    out = set()
    cfg = ROOT / "_config.yml"
    if not cfg.exists():
        return out
    in_block = False
    for line in cfg.read_text(encoding="utf-8").splitlines():
        if line.startswith("exclude:"):
            in_block = True
            continue
        if in_block:
            m = re.match(r"\s+-\s+(.+?)\s*$", line)
            if not m:
                if line.strip() and not line.startswith((" ", "#")):
                    break
                continue
            out.add(m.group(1).rstrip("/"))
    return out


def published_html():
    excludes = jekyll_excludes()
    pages = []
    for path in sorted(ROOT.rglob("*.html")):
        rel = path.relative_to(ROOT)
        if any(p in SKIP_DIRS or p.startswith((".", "_")) for p in rel.parts):
            continue
        if rel.as_posix() in excludes or any(
                "/".join(rel.parts[: i + 1]) in excludes for i in range(len(rel.parts))):
            continue
        pages.append(rel)
    return pages


def page_url(rel):
    posix = rel.as_posix()
    if rel.name == "index.html":
        return SITE + "/" + posix[: -len("index.html")]
    return SITE + "/" + posix[: -len(".html")]


def md_rel(rel):
    return rel.with_suffix(".md")


def md_url(rel):
    return SITE + "/" + md_rel(rel).as_posix()


def meta_content(head, name):
    for meta in find_all(head, "meta"):
        if meta.attrs.get("name", "").lower() == name:
            return meta.attrs.get("content", "")
    return None


def page_info(rel, text):
    """Returns (copy or None, reason it was skipped, warnings)."""
    tree = parse(text)
    head = find(tree, "head") or tree
    warnings = []
    robots = (meta_content(head, "robots") or "").lower()
    if "noindex" in robots:
        return None, "noindex", warnings
    for meta in find_all(head, "meta"):
        if meta.attrs.get("http-equiv", "").lower() == "refresh":
            return None, "redirect", warnings
    main = find(tree, "main")
    if main is None:
        return None, "no <main>", warnings
    url = page_url(rel)
    for link in find_all(head, "link"):
        if link.attrs.get("rel", "").lower() == "canonical" and link.attrs.get("href", "") != url:
            warnings.append("canonical is %s, not %s; the copy names the page's own URL"
                            % (link.attrs.get("href", ""), url))
    title_node = find(head, "title")
    title = WS.sub(" ", raw_text(title_node)).strip() if title_node else rel.stem
    html_el = find(tree, "html")
    lang = html_el.attrs.get("lang", "").strip() if html_el is not None else ""
    body = Renderer(url).blocks(main)
    header = [
        "# " + escape(title),
        "",
        "- HTML page: " + url,
        "- Language: " + (lang or "unknown"),
        "- Generated from %s; %s" % (url, NOTE),
    ]
    text = "\n".join(header) + "\n\n" + "\n\n".join(body) + "\n"
    return text, None, warnings


def head_link(rel):
    return '<link rel="alternate" type="text/markdown" href="%s" />' % md_url(rel)


# A whole head line that links a Markdown copy of this site: what head_link() writes.
MD_LINK_LINE = re.compile(r'^[ \t]*<link rel="alternate" type="text/markdown" href="%s/[^"\s]*\.md" />[ \t]*\n'
                          % re.escape(SITE), re.M)
LLMS_LINK_LINE = re.compile(r'^([ \t]*)<link rel="alternate" type="text/markdown" href="%s/(?:no-)?llms\.txt"'
                            % re.escape(SITE), re.M)


def with_head_link(rel, text, has_copy):
    """The page with exactly the right Markdown alternate link in its head.

    Every line in the head that links a Markdown copy of this site is removed first, so a
    link to a copy that no longer exists (the page got noindex, lost <main>, or was renamed)
    disappears. A page with a copy then gets its own link, just before the llms.txt link and
    with the same indentation. A page that is already right comes back unchanged."""
    head_end = text.find("</head>")
    if head_end < 0:
        return text
    head = MD_LINK_LINE.sub("", text[:head_end])
    if has_copy:
        llms = LLMS_LINK_LINE.search(head)
        if llms:
            at, indent = llms.start(), llms.group(1)
        else:
            at = head.rfind("\n") + 1
            indent = re.match(r"[ \t]*", head[at:] + text[head_end:]).group(0) + "  "
        head = head[:at] + indent + head_link(rel) + "\n" + head[at:]
    return head + text[head_end:]


LLMS_LINE = re.compile(r"^(- \[[^\]]*\]\((%s/[^)\s]*)\): .*?)( Markdown: \S+)?$" % re.escape(SITE))


def with_llms_markdown(text, copies):
    out = []
    for line in text.split("\n"):
        m = LLMS_LINE.match(line)
        if m:
            target = copies.get(m.group(2))
            line = m.group(1) + (" Markdown: " + target if target else "")
        out.append(line)
    return "\n".join(out)


# ------------------------------------------------------------------------------- main

def git_tracked():
    """Paths git tracks (staged included), or None outside a git checkout of this folder."""
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
        if Path(top).resolve() != ROOT:
            return None
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return set(filter(None, out.split("\0")))


def main():
    check = "--check" in sys.argv[1:]
    quiet = "--quiet" in sys.argv[1:]
    unknown = [a for a in sys.argv[1:] if a not in ("--check", "--quiet")]
    if unknown:
        print("usage: generate_markdown.py [--check] [--quiet]", file=sys.stderr)
        return 2
    say = (lambda *a: None) if quiet else print

    stale, wrote = [], []
    copies = {}          # page URL -> Markdown URL, for llms.txt
    expected_md = set()

    for rel in published_html():
        path = ROOT / rel
        html_text = path.read_text(encoding="utf-8")
        if rel.as_posix() in SKIP_PAGES:
            md, reason, warnings = None, "error page", []
        else:
            md, reason, warnings = page_info(rel, html_text)
        for w in warnings:
            say("generate_markdown: note: %s: %s" % (rel, w))
        if md is None:
            say("generate_markdown: skip %s (%s)" % (rel, reason))
        else:
            copies[page_url(rel)] = md_url(rel)
            mdp = ROOT / md_rel(rel)
            expected_md.add(mdp)
            if not mdp.exists() or mdp.read_bytes() != md.encode("utf-8"):
                stale.append(str(md_rel(rel)))
                if not check:
                    mdp.write_bytes(md.encode("utf-8"))
                    wrote.append(str(md_rel(rel)))
        # Pages without a copy pass through here too: a Markdown link left in their head is stale.
        updated = with_head_link(rel, html_text, md is not None)
        if updated != html_text:
            stale.append("%s (head link)" % rel)
            if not check:
                path.write_bytes(updated.encode("utf-8"))
                wrote.append("%s (head link)" % rel)

    # Generated copies whose page is gone or no longer gets a copy.
    for mdp in sorted(ROOT.rglob("*.md")):
        rel = mdp.relative_to(ROOT)
        if any(p in SKIP_DIRS or p.startswith((".", "_")) for p in rel.parts) or mdp in expected_md:
            continue
        head = mdp.read_text(encoding="utf-8", errors="replace").split("\n", 6)[:6]
        if any(line.startswith("- Generated from ") and line.endswith(NOTE) for line in head):
            stale.append("%s (orphan: no page)" % rel)
            if not check:
                mdp.unlink()
                wrote.append("%s (removed)" % rel)

    for name in LLMS_FILES:
        p = ROOT / name
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        updated = with_llms_markdown(text, copies)
        if updated != text:
            stale.append(name)
            if not check:
                p.write_bytes(updated.encode("utf-8"))
                wrote.append(name)

    if check:
        tracked = git_tracked()
        if tracked is not None:
            for mdp in sorted(expected_md):
                rel = mdp.relative_to(ROOT).as_posix()
                if mdp.exists() and rel not in tracked:
                    stale.append("%s (not tracked by git: git add it)" % rel)
        if stale:
            for s in stale:
                print("generate_markdown: stale: %s" % s, file=sys.stderr)
            print("generate_markdown: %d stale; run python3 generate_markdown.py and git add "
                  "the copies" % len(stale), file=sys.stderr)
            return 1
        say("generate_markdown: %d copies, head links and llms files are current" % len(copies))
        return 0
    for w in wrote:
        say("generate_markdown: wrote %s" % w)
    say("generate_markdown: %d copies current (%d file(s) written)" % (len(copies), len(wrote)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
