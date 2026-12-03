"""Markdown parsing for Logseq-style syntax.

Extracts the structural signals from raw markdown:
- `[[wiki links]]` -> links (with optional `|alias`)
- `#tags`          -> tags (excluding headings, [[..]] internals, code, URLs)
- `key:: value`    -> properties (line-leading, optional list bullet)

All three signals skip code: fenced blocks, inline backticks, and
4-space-indented blocks (tab-indented lines stay visible — those are
Logseq outline bullets, not code).

All functions are pure (no I/O) so both the API layer and the importer
can share them.
"""
import re

# [[target]] or [[target|alias]]
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")

# A tag: '#' at a word boundary, followed by word chars (incl. CJK via \w)
# or hyphens only. Excludes headings ("# ", "## " via lookbehind), org
# markers ("#+BEGIN_..."), URL anchors ("a#frag") and mid-word hashes
# ("foo#bar"). Punctuation (half/full-width brackets, commas...) terminates
# the tag instead of being captured into it.
#
# The lookbehind is ASCII-only on purpose: Python's \w matches CJK, so a
# CJK-aware lookbehind would reject "第12周#Monday" while the front-end
# (JS \w is ASCII-only) still autocompletes it — the two rules would drift
# apart. The tag *body* stays \w so CJK tag names ("#采购") still work.
TAG_RE = re.compile(r"(?<![0-9A-Za-z_#])#(?!\+)([\w-]+)")

# Fenced code blocks (``` / ~~~) and inline code are never parsed.
CODE_RE = re.compile(r"(?s)(```.*?```|~~~.*?~~~|`[^`\n]*`)")

# Indented code blocks. CODE_RE only knew fenced blocks and inline backticks,
# so `#tag` / `[[link]]` / `key:: value` written inside a 4-space-indented
# block were still indexed while the renderer (markdown-it) drew them as code
# — the sidebar and backlink panel disagreed with the page body.
#
# The rule is 4+ **spaces** only, on purpose: real pages here are Logseq
# outlines indented with tabs, and a tab-indented line is a bullet whose tags
# and links are genuine.
#
# A line only *opens* a block when the line above it is blank, and the text
# after the indent is not a list bullet / quote marker (those are list-item
# continuations, not code).
INDENT_CODE_LINE_RE = re.compile(r"^ {4,}(?![ \t]*(?:[-*+]\s|\d+[.)]\s|>))")

# URLs are stripped before tag extraction: a '#' inside a URL is a fragment
# ("https://x.com/#grid12", "…#cookie"), never a tag. The character class
# stops at whitespace and at the punctuation that commonly closes a URL in
# prose or a markdown link.
URL_RE = re.compile(r"(?i)\b(?:https?|ftp)://[^\s)\]\"'<>]+")

# Property line: optional list bullet, then `key:: value`.
PROPERTY_RE = re.compile(r"^\s*-?\s*([^\s:：]+)::\s*(.*)$")


def _indented_code_lines(content: str) -> list[int]:
    """0-based line numbers that belong to indented code blocks.

    与 _mask_indented_code 共享同一套判定（首个非空行后、且以 4+ 空格开头、
    不是列表/引用续行）。单独抽出来的理由：替换链接时需要知道**哪些行是代码**，
    屏蔽成空格之后 CODE_RE 就再也找不到它了。
    """
    lines = content.split("\n")
    if not any(INDENT_CODE_LINE_RE.match(line) for line in lines):
        return []
    out: list[int] = []
    prev_blank = True
    for i, line in enumerate(lines):
        if not line.strip():
            prev_blank = True
            continue
        if prev_blank and INDENT_CODE_LINE_RE.match(line):
            out.append(i)
            prev_blank = True
            continue
        prev_blank = False
    return out


def _mask_indented_code(content: str) -> str:
    """Blank indented code blocks, keeping line numbers stable.

    Blanking (rather than deleting) means callers that echo a line number
    still point at the right place in the original text. 用**等长空格**
    而不是 ""：偏移若变化，任何「把位置映射回原文」的调用方（rewrite_links）
    都会静默错位。
    """
    idx = _indented_code_lines(content)
    if not idx:
        return content
    lines = content.split("\n")
    for i in idx:
        lines[i] = " " * len(lines[i])
    return "\n".join(lines)


def _strip_code(content: str) -> str:
    """Return content with every kind of code removed.

    Indented blocks are masked first (that needs the original line
    structure), then fenced blocks and inline backticks are collapsed.
    """
    return CODE_RE.sub(" ", _mask_indented_code(content))


def extract_links(content: str) -> set[str]:
    """Return the set of link targets from `[[...]]`, resolving aliases.

    Code is stripped first: a `[[target]]` inside a code block (a TOML table
    header, a doc snippet) is not a link to a page.
    """
    targets: set[str] = set()
    for m in WIKILINK_RE.finditer(_strip_code(content)):
        inner = m.group(1).strip()
        # [[target|alias]] -> target is before the first '|'
        target = inner.split("|", 1)[0].strip()
        if target:
            targets.add(target)
    return targets


def extract_tags(content: str) -> set[str]:
    """Return the set of tags from `#tag`, ignoring [[..]] internals, headings,
    and anything inside code blocks or inline code."""
    # Strip code first (fenced, inline *and indented*), then wiki-link
    # brackets so a tag inside [[#x]] is not double-counted, then URLs so
    # "#frag" is not read as a tag.
    stripped = _strip_code(content)
    stripped = WIKILINK_RE.sub(" ", stripped)
    stripped = URL_RE.sub(" ", stripped)
    tags = {m.group(1).rstrip("-") for m in TAG_RE.finditer(stripped)}
    return {t for t in tags if t}


def extract_properties(content: str) -> dict[str, str | None]:
    """Return properties from line-leading `key:: value` pairs.

    Code is stripped first: sample output and TOML snippets inside a block
    must not turn into page properties.
    """
    props: dict[str, str | None] = {}
    for line in _strip_code(content).splitlines():
        m = PROPERTY_RE.match(line)
        if m:
            key = m.group(1)
            value = m.group(2).strip()
            props[key] = value or None
    return props




def _code_spans(content: str) -> list[tuple[int, int]]:
    """[start, end) 区间：内容里所有「代码」的位置。

    与 extract_links 用同一套规则（_strip_code = CODE_RE over _mask_indented_code），
    保证「索引里算链接的」和「rename 会改写的」是同一批。

    两块都要收：缩进块被屏蔽成等长空格，CODE_RE 看不见它 ——
    只靠 CODE_RE 的话，缩进块里的 [[链接]] 会被当成正文改写掉（实测踩过）。
    """
    spans: list[tuple[int, int]] = []
    # ① 缩进代码块：整行区间
    lines = content.split("\n")
    offset = 0
    starts = []
    for line in lines:
        starts.append(offset)
        offset += len(line) + 1          # +1 是那个 \n
    for i in _indented_code_lines(content):
        spans.append((starts[i], starts[i] + len(lines[i])))
    # ② 围栏块与行内反引号（在屏蔽后的文本上找，偏移与原文一致）
    masked = _mask_indented_code(content)
    for m in CODE_RE.finditer(masked):
        spans.append((m.start(), m.end()))
    return spans


def rewrite_links(content: str, old_name: str, new_name: str) -> tuple[str, int]:
    """Rewrite `[[old_name]]` / `[[old_name|alias]]` to the new name.

    Returns (new_content, replaced_count). Code (fenced blocks, inline
    backticks, indented blocks) is left untouched — a `[[..]]` in a code
    sample is not a link, and rewriting it would corrupt the sample.
    """
    needle = old_name.casefold()
    spans = _code_spans(content)
    pieces: list[str] = []
    last = 0
    count = 0
    for m in WIKILINK_RE.finditer(content):
        # 落在任何代码区间内 → 原样保留
        if any(s <= m.start() < e for s, e in spans):
            continue
        inner = m.group(1)
        target = inner.split("|", 1)[0].strip()
        if target.casefold() != needle:
            continue

        pieces.append(content[last:m.start(1)])
        alias = inner.split("|", 1)[1] if "|" in inner else None
        # 保留原来的写法风格：有别名就保留别名
        pieces.append(new_name + ("|" + alias if alias is not None else ""))
        last = m.end(1)
        count += 1

    if not count:
        return content, 0
    pieces.append(content[last:])
    return "".join(pieces), count

def find_link_lines(content: str, target: str, max_lines: int = 3) -> list[str]:
    """Return up to `max_lines` lines that reference `target` via [[wikilink]].

    Case-insensitive; alias form ([[target|alias]]) counts. Used to show
    the quoting line in backlink previews.
    """
    needle = target.casefold()
    out: list[str] = []
    for line in content.splitlines():
        for m in WIKILINK_RE.finditer(line):
            link_target = m.group(1).split("|", 1)[0].strip()
            if link_target.casefold() == needle:
                out.append(line.strip()[:200])
                break
        if len(out) >= max_lines:
            break
    return out


def parse(content: str) -> dict:
    """Parse content and return all structural signals at once."""
    return {
        "links": extract_links(content),
        "tags": extract_tags(content),
        "properties": extract_properties(content),
    }
