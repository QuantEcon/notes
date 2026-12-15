"""Sanitise notebooks so that they cannot run script in a reader's browser (design, section 7).

``notes-sanitise PATH...`` checks notebooks, or folders searched for *.ipynb, and exits 1 if
the sanitiser would change or reject any; with --changed FILE, only those in the folders
notebooks/<slug> that FILE lists a path in. ``notes-sanitise --write OUTPUT NOTEBOOK`` writes
the sanitised notebook to OUTPUT, a new file. Each change is printed as a line: the cell,
the output, the MIME type or field, what was removed and why. Each notebook is sanitised in
a child process (sanitise_bounded), which --time-limit and --memory-limit bound.

This ingestion pass does only what holds whichever renderer is used (QuantEcon/project-
notes#43); escaping a renderer's own syntax (Pandoc attributes, shortcodes, MyST roles, TeX
links, code fences) is the render-time pass. The rules are allowlists:

- An output keeps the types in MIME_TYPES, an image only if it is base64 data. JavaScript,
  widget views, Plotly, Bokeh, Vega, JSON, SVG (it can carry script) and unknown types are
  removed with their metadata, and an output with nothing left goes.
- text/html, and raw cells whose raw_mimetype is text/html, are cleaned by nh3 to TAGS and
  ATTRIBUTES, with links to http, https, mailto or relative addresses; an img src may also
  be a PNG, JPEG or GIF data URL or an attachment. <style> elements go with their CSS,
  which would apply to the whole page. Table elements may keep the class and the style
  attributes that pandas writes, if the CSS has none of UNSAFE_CSS: no url(), @import or
  escape.
- Markdown (cells and text/markdown outputs), text/latex and other raw cells are changed
  only where needed. A "<" that could open a tag is kept if it opens an allowed tag that
  nh3 leaves as it is, an allowed end tag, a comment or declaration with no "<" inside, an
  http, https or mailto autolink, or nothing however it is read (see _harmless). Otherwise,
  outside code and maths, a tag becomes what nh3 makes of it and a comment goes; any other
  "<" gets a space after it, which no parser reads as a tag. So does one in code or maths,
  as in a CommonMark HTML block (a line starting <div>, say) backticks make no code. Tags
  lose attribute values that break lines, where such a block can end (see _clean_tag).
- In markdown and HTML, a link or image target with a scheme other than http, https,
  mailto, attachment or an image data URL gets a "#" in front, which makes it a fragment.
  Schemes are read as browsers and Pandoc read them: after removing character references,
  tabs, newlines, "\\" and leading spaces, Unicode ones included. A target or img src
  naming an attachment gets one too, unless it is plainly "attachment:" and the name of
  an attachment that the cell keeps (nbconvert stops at any other).
- Cell sources and text outputs are stored as nbformat writes them, as lists of lines, so
  that renderers read the lines that were checked. Outputs lose control characters other
  than tab, newline, carriage return and ANSI colours (ESC [ ... m).
- Attachments keep only PNG, JPEG and GIF images, and widget state (metadata.widgets) goes.
  Other metadata, code and streams are kept: renderers show them as text.

Front matter (see _front_matter), a Quarto "#|" option or shortcode in code, HTML nested
more than MAX_DEPTH deep (a quick, rough count), a text still changing after MAX_PASSES
passes, and a file that notes-validate rejects as a notebook reject the notebook. So does
one that takes sanitise_bounded more than TIME_LIMIT seconds or MEMORY_LIMIT bytes: nh3 can
take time or memory in the square of the size of some HTML, or worse. Its content is never
executed, imported or evaluated; no network is used. A clean notebook is unchanged: sanitise returns
it as it was, with no changes, and dumps writes it as nbformat does. Sanitising twice
changes nothing more than once.
"""

from __future__ import annotations

import argparse
import base64
import bisect
import html
import json
import math
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path

import nh3

from notes_tools.validate import MAX_NOTEBOOK_BYTES, MAX_PROBLEMS, Problem, _paths, load_notebook

TIME_LIMIT = 20  # seconds, for sanitise_bounded
MEMORY_LIMIT = 1_000_000_000  # bytes of address space, for sanitise_bounded
TOO_COMPLEX = "too complex to check: simplify or remove its largest HTML outputs"
# sanitise_bounded's child, which imports the parent's package, and its exit code when it
# runs out of memory.
CHILD = ("import sys; sys.path.insert(0, sys.argv[1]); "
         "from notes_tools.sanitise import _child; _child()")
OUT_OF_MEMORY = 3

IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif"})
MIME_TYPES = IMAGE_TYPES | {"text/plain", "text/latex", "text/markdown", "text/html"}
KINDS = {"text/html": "html", "text/markdown": "markdown", "text/latex": "literal"}
TAGS = frozenset("""
    a abbr b blockquote br caption center cite code col colgroup dd del details div dl dt em
    figcaption figure h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q s samp small span
    strike strong sub summary sup table tbody td tfoot th thead tr tt u ul var wbr""".split())
TABLE = {"caption", "col", "colgroup", "table", "tbody", "td", "tfoot", "th", "thead", "tr"}
ATTRIBUTES = {
    "*": {"lang", "title"},
    "a": {"href"},
    "img": {"align", "alt", "height", "src", "width"},
    "ol": {"start"},
    **{tag: {"align"} for tag in ("div", "p")},
    **{tag: {"align", "class", "style"} for tag in TABLE},  # pandas writes class and style
}
for _tag, _names in [("table", {"border"}), ("col", {"span"}), ("colgroup", {"span"}),
                     ("td", {"colspan", "rowspan", "valign", "halign"}),
                     ("th", {"colspan", "rowspan", "scope", "valign", "halign"})]:
    ATTRIBUTES[_tag] |= _names
# CSS that could load or run anything: "(" (url(), image-set(), expression()), "@" (@import),
# "\\" (escapes), "<" and the old script hooks.
UNSAFE_CSS = re.compile(r"[(@\\<]|javascript:|behavior|binding|expression", re.I)
MAX_PASSES = 5
# nh3 takes time in the square of how deep HTML nests; real outputs nest a few levels deep.
# _too_deep only rejects the plainest cases quickly: sanitise_bounded bounds the rest.
MAX_DEPTH = 256
CONTROLS_REMOVED = "removed: control characters, or ANSI escapes other than colours"
VOID = frozenset({"br", "col", "hr", "img", "wbr"})
# For _too_deep: void elements and those whose end tags can be left out, and raw text.
UNNESTED = frozenset("""area base br col embed hr img input link meta param source track wbr
    caption colgroup dd dt li optgroup option p rb rp rt rtc tbody td tfoot th thead tr""".split())
RAW_TEXT = frozenset("iframe noembed noframes noscript script style textarea title xmp".split())
# Tags that an HTML parser drops outside a table, and the table they are cleaned in.
CONTEXT = {
    **dict.fromkeys(["td", "th"], "<table><tbody><tr>{}</tr></tbody></table>"),
    "tr": "<table><tbody>{}</tbody></table>",
    **dict.fromkeys(["caption", "colgroup", "tbody", "tfoot", "thead"], "<table>{}</table>"),
    "col": "<table><colgroup>{}</colgroup></table>",
}

SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")
LINK_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+:(?=[^ \t\n\r])")  # Pandoc links <a+:x
DATA_IMAGE = re.compile(r"data:image/(?:png|jpeg|gif)[;,]", re.I)
# A "<" that an HTML parser reads as the start of a tag, end tag, comment or declaration.
OPENER = re.compile(r"<(?=[A-Za-z!?]|/[A-Za-z])")
# A tag, ending at its ">", as an HTML parser reads it (HTML standard, section 13.2.5).
TAG = re.compile(r"""</?[A-Za-z][^\t\n\f\r />]*+(?:[\t\n\f\r /]++|[^\t\n\f\r />][^\t\n\f\r />=]*+
    (?:[\t\n\f\r ]*+=[\t\n\f\r ]*+(?:"[^"]*+"|'[^']*+'|[^\t\n\f\r >"'][^\t\n\f\r >]*+|(?=>))
    |(?![\t\n\f\r ]*+=)))*+>""", re.X)
NAME = re.compile(r"</?([^\t\n\f\r />]*)")
END_TAG = re.compile(r"</[A-Za-z][A-Za-z0-9]*+[\t\n\f\r ]*+>")
SELF_CLOSING = re.compile(r"[\t\n\f\r ]*/[\t\n\f\r ]*>$")
COMMENT_END = re.compile(r"--!?>")
# For _harmless: a tag name with a character that no element name has, and a valued attribute.
ODD_NAME = re.compile(r"[A-Za-z0-9-]*+[^A-Za-z0-9\t\n\f\r />-]")
VALUED = re.compile(r"""(?<=[\t\n\f\r /])[A-Za-z0-9-]++[\t\n\f\r ]*+=|=[\t\n\f\r ]*+["']""")
AUTOLINK = re.compile(r"<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*|[\w.!#$%&'*+/=?^`{|}~-]+@"
                      r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)>", re.A)  # CommonMark 0.31, 6.5
# Where a link or image target starts: after "](" or "]:", spaces and an optional "<". Only
# a target with ":", "&" or "\" in its first 100 characters can name a scheme, or one that
# is cut short there while it might still be naming one. Some renderers (Python-Markdown)
# end a target only at ")" or ">", Pandoc strips Unicode spaces from it, and browsers remove
# tabs and newlines from URLs.
TARGET = re.compile(r"""\][(:]\s*+(?:<(?=[^<>:&\\]{0,99}[:&\\]|[\s\0-\x20A-Za-z0-9+.-]{100})
    |(?!<)(?=[^ <>:&\\]{0,99}[:&\\]|[\s\0-\x20A-Za-z0-9+.-]{100}))""", re.X)
# Where an img src naming an attachment starts, in a tag as nh3 writes it; a "\" or space
# before the name, which _browser_url removes, too.
ATTACHMENT_SRC = re.compile(r'<img(?: [^\s"\'>/=]+="[^"]*")*? src="'
                            r'(?=(?:[\s\0-\x20\\]|&nbsp;)*(?i:attachment):)')
TARGET_TEXT = {"": re.compile(r"[^ <>]{0,100}"),  # up to a space
               "<": re.compile(r"[^<>]{0,100}"),  # in <...>, up to the ">"
               '"': re.compile(r'[^"]{0,100}')}  # an img src
# A plain attachment link: a name in characters that nbconvert looks up as written (mistune
# escapes others), and what may follow it in each form of target, ending it there.
ATTACHMENT_LINK = re.compile(r"attachment:([A-Za-z0-9._~-]+)")
ENDS = {"": {"", " ", ")", "\t", "\n", "\f", "\r"}, "<": {">"}, '"': {'"'}}
DANGLING = re.compile(r"#[\s\0-\x20]*attachment:", re.I)  # an attachment link made a fragment
FRAGMENT = re.compile(r"\][(:]\s*+<?#(?![\s\0-\x20]*attachment:)", re.I)  # any other one
# Delimiters of code spans, fenced code and maths.
DELIMITER = re.compile(r"""^[ ]{0,3}(?P<fence>`{3,}|~{3,})|\\[\\$`]|(?P<ticks>`+)
    |(?P<maths>\$\$?|\\[(\[]|\\[)\]]|\\(?:begin|end)\{[^{}\n]{1,40}\})""", re.M | re.X)
CLOSER = {"$": "$", "$$": "$$", "\\(": "\\)", "\\[": "\\]"}
MARKUP = re.compile(r"""<(/?[A-Za-z][^\t\n\f\r />]*)|[\t\n\f\r /"']([A-Za-z][\w:.-]*)\s*=""")
# A control character other than tab, newline and carriage return, or an ANSI escape
# sequence; an ANSI colour (group 1) is kept.
CONTROL = re.compile(r"(\x1b\[[0-9;]*m)|\x1b\[[0-?]*[ -/]*[@-~]?"
                     r"|[\0-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# Quarto reads "#| key: value" lines at the top of a code cell, with the comment characters
# of any language, as options, and expands shortcodes in code.
CELL_OPTION = re.compile(r"[^\w\s|\"'`]{1,3}[^\S\n]*\|")  # "#|", "//|", "--|"... on line 1
SHORTCODE = re.compile(r"\{\{(?=[<%])")
QUOTE = re.compile(r"[ \t>]*")  # spaces and block quote marks before a line
# The first line of a YAML mapping: "?" (an explicit key), "{", a key and a colon, or only a
# tag or anchor, whose node follows. "- " starts a list instead.
MAPPING = re.compile(r"""(?!-(?:\s|$))(?:[?{]|(?:[!&]\S*\s*)+$|.*?(?::(?:\s|$)|["']:))""")
# For _examples: a line that starts with a fence, and an opening backtick fence that names a
# language. Quarto finds code blocks with ^([\t >]*`{3,})[^`\n]*\n[\W\w]*?\n\1\s*$, so the
# prefix is any tabs, spaces and quote marks, and the closing line repeats it exactly.
FENCE_LINE = re.compile(r"[\t >]*(?:`{3}|~{3})")
OPENING = re.compile(r"([\t >]*`{3,})[ \t]*[^\s`][^`]*")


class Rejected(Exception):
    """The notebook cannot be sanitised; the message says why."""


@dataclass(frozen=True)
class Change:
    cell: int | None  # the index of the cell, or None for the notebook's metadata
    output: int | None  # the index of the output in the cell as it was, or None
    what: str  # a MIME type, "output", "source", "text", "error", "attachments" or a field
    why: str  # what was removed or changed, and why

    def __str__(self):
        where = "" if self.cell is None else f"cell {self.cell}, "
        where += "" if self.output is None else f"output {self.output}, "
        return f"{where}{self.what}: {self.why}"


def _browser_url(url):
    """A URL, its character references decoded, as a browser (or a renderer that strips
    Unicode spaces from it) reads its scheme. A "\\" goes too, which is safe: no scheme has one."""
    return re.sub(r"^[\s\x00-\x20]+", "", re.sub(r"[\t\n\r\\]", "", url))


def _safe_url(url, image=False):
    """Whether a URL, its character references decoded, may be a link or (image) img src."""
    if not (scheme := SCHEME.match(url := _browser_url(url))):
        return True  # a relative address
    scheme = scheme[1].lower()
    return scheme in ("http", "https", "mailto") or image and (
        scheme == "attachment" or bool(DATA_IMAGE.match(url)))


def _attribute_filter(tag, attribute, value):
    if attribute in ("href", "src") and not _safe_url(value, (tag, attribute) == ("img", "src")):
        return None
    return None if attribute == "style" and UNSAFE_CSS.search(value) else value


def _cleaner(tags, attributes, clean_content_tags):
    return nh3.Cleaner(tags=set(tags), attributes=attributes, attribute_filter=_attribute_filter,
                       clean_content_tags=clean_content_tags, link_rel=None,
                       url_schemes={"http", "https", "mailto", "data", "attachment"})


CLEANER = _cleaner(TAGS, ATTRIBUTES, {"script", "style"})  # those two go with their content


@lru_cache(maxsize=1024)
def _clean_tag(name, tag):
    """The start tag that nh3 makes of tag, an allowed tag named name, or "" if none, without
    attributes whose values break lines: in markdown, a CommonMark HTML block can end at the
    break, and the rest of the value is read as markdown, which can close it early."""
    cleaned = CLEANER.clean(CONTEXT.get(name, "{}").format(
        tag if name in VOID else f"{tag}</{name}>"))
    found = re.search(f'<{name}(?: [^\\s"\'>/=]+="[^"]*")*>', cleaned)
    return re.sub(r' [^\s"\'>/=]+="[^"\r\n]*[\r\n][^"]*"', "", found.group()) if found else ""


@lru_cache(maxsize=1024)
def _unsafe_target(raw, names, form="", after=""):
    """Whether a link target or img src is not allowed. raw is its first 100 characters as
    written, after the character after them, and form the "<" or '"' before it, if any. Its
    scheme may not be allowed, or it may be an attachment link that is not plainly one to a
    name in names: "attachment:", the name in ATTACHMENT_LINK, and the end of the target.
    A character reference that 100 characters cut short is left out."""
    url = re.sub(r"&[#\w]*$", "", raw) if len(raw) == 100 else raw
    url = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", html.unescape(url) if "&" in url else url)
    url = _browser_url(url)
    if len(raw) == 100 and re.fullmatch("[A-Za-z0-9+.-]*", url) or not _safe_url(url, True):
        return True
    if url[:11].lower() != "attachment:":
        return False
    link = ATTACHMENT_LINK.match(raw)
    return not (link and link[1] in names and (raw[link.end():] or after)[:1] in ENDS[form])


def _targets(text, names):
    """Put a "#" before each link or image target, then each attachment img src, not allowed."""
    for pattern in (TARGET, ATTACHMENT_SRC):
        pieces, done = [], 0
        for found in pattern.finditer(text):
            form = found.group()[-1] if found.group()[-1] in '<"' else ""
            raw = TARGET_TEXT[form].match(text, found.end())[0]
            end = found.end() + len(raw)
            if _unsafe_target(raw, names, form, text[end:end + 1]):
                pieces += [text[done:found.end()], "#"]
                done = found.end()
        text = "".join(pieces) + text[done:]
    return text


def _literal_ranges(text):
    """The (start, end) of each code span, fenced code block and maths span, roughly."""
    tokens = []  # (start, end, key, the key of its closer or None)
    for found in DELIMITER.finditer(text):
        token = found.group()
        if found["fence"]:
            key = closer = "fence" + token[-1]
        elif found["ticks"]:
            key = closer = token
        elif found["maths"]:
            key, closer = token, CLOSER.get(token, token.replace("\\begin", "\\end"))
        else:
            continue  # an escaped character
        tokens.append((found.start(), found.end(), key, closer))
    later = defaultdict(list)
    for index, token in enumerate(tokens):
        later[token[2]].append(index)
    ranges, index = [], 0
    while index < len(tokens):
        start, _, key, closer = tokens[index]
        if (position := bisect.bisect_right(later[closer], index)) < len(later[closer]):
            index = later[closer][position]
            ranges.append((start, tokens[index][1]))
        elif key.startswith("fence"):
            return [*ranges, (start, len(text))]  # an unclosed fence runs to the end
        index += 1
    return ranges


def _harmless(text, start, closers, valued):
    """Whether the "<" at start opens nothing, however it is read. As raw HTML, its tag runs
    to the next ">" with no quoted value; its name has a character that no element name has,
    so it is no CommonMark tag either; it is no autolink; and no attribute whose name is
    letters, digits and hyphens has a value. Nor is it "<" and a scheme that is not allowed,
    which Pandoc reads as a link however the rest of it is written."""
    scheme = LINK_SCHEME.match(text, start + 1)
    if not ODD_NAME.match(text, start + 1) or scheme and not _safe_url(scheme.group()):
        return False
    position = bisect.bisect_left(closers, start)
    stop = closers[position] if position < len(closers) else len(text)
    position = bisect.bisect_left(valued, start)
    return ((position == len(valued) or valued[position] > stop)
            and not AUTOLINK.fullmatch(text, start, stop + 1))


def _opening(text, start, end, literal, index):
    """Return (where the construct at start ends, its replacement or None to keep it).

    end is the next "<" or the end of text, literal is whether start is in code or maths,
    and index is (comment ends, ">" positions, VALUED positions) in text.
    """
    comment_ends, closers, valued = index
    if text.startswith("<!--", start):
        position = bisect.bisect_left(comment_ends, (start + 2, 0))  # <!--> ends a comment
        if position < len(comment_ends):
            stop = comment_ends[position][1]
            if stop <= end:
                return stop, None  # a comment with no "<" inside
            if not literal:
                return stop, ""
        return start + 1, "< "
    if text[start + 1] in "!?":
        stop = text.find(">", start, end)
        return (stop + 1, None) if stop >= 0 else (start + 1, "< ")
    tag = ""
    if found := TAG.match(text, start, end):  # complete before the next "<"
        tag, stop, name = found.group(), found.end(), NAME.match(found.group())[1]
        if (AUTOLINK.fullmatch(tag) and re.search("[:@]", name)  # read as a tag, no attribute
                and not re.search(r"[\"']|/[A-Za-z0-9-]+=", tag) and _safe_url(tag[1:-1])):
            return stop, None
        name = name.lower()
        if tag[1] == "/" and name in TAGS and END_TAG.fullmatch(tag):
            return stop, None
        if tag[1] != "/" and name in TAGS and _clean_tag(name, tag) == SELF_CLOSING.sub(">", tag):
            return stop, None
    if _harmless(text, start, closers, valued):
        return start + 1, None
    if tag and not literal:
        return stop, _clean_tag(name, tag) if tag[1] != "/" and name in TAGS else ""
    return start + 1, "< "


def _openers(text, literal):
    """Keep, rewrite, remove or neutralise each "<" that could open a tag."""
    ranges = [(0, len(text))] if literal else _literal_ranges(text)
    starts = [start for start, _ in ranges]
    index = ([found.span() for found in COMMENT_END.finditer(text)],
             [found.start() for found in re.finditer(">", text)],
             [found.start() for found in VALUED.finditer(text)])
    pieces, done = [], 0
    for found in OPENER.finditer(text):
        if (start := found.start()) < done:
            continue  # inside a comment that was removed
        if (end := text.find("<", start + 1)) < 0:
            end = len(text)
        position = bisect.bisect_right(starts, start) - 1
        inside = position >= 0 and start < ranges[position][1]
        stop, replacement = _opening(text, start, end, inside, index)
        if replacement is not None:
            pieces += [text[done:start], replacement]
            done = stop
    return "".join(pieces) + text[done:]


def _too_deep(text, foreign):
    """Whether an HTML parser may nest text's elements more than MAX_DEPTH deep, counting
    start tags not yet ended but not comments or elements that are void or end without an
    end tag. Raw text elements (<script>...) hold text, or if foreign and inside SVG or
    MathML, markup, where <![CDATA[ starts text. A rough count: _clean_text tries both."""
    stack, position, lowered = [], 0, text.lower()

    def in_foreign():
        return foreign and ("svg" in stack or "math" in stack)

    while (start := text.find("<", position)) >= 0:
        if text.startswith("<!--", start):
            end = COMMENT_END.search(text, start + 2)
            position = end.end() if end else len(text)
        elif text.startswith("<![CDATA[", start) and in_foreign():
            position = end + 3 if (end := text.find("]]>", start)) >= 0 else len(text)
        elif tag := TAG.match(text, start):
            position, name = tag.end(), NAME.match(tag.group())[1].lower()
            if tag.group()[1] == "/" and name in stack:
                del stack[len(stack) - 1 - stack[::-1].index(name):]
            elif tag.group()[1] != "/" and name not in UNNESTED:
                stack.append(name)
                if len(stack) > MAX_DEPTH:
                    return True
                if name in RAW_TEXT and not in_foreign() and (
                        position := lowered.find(f"</{name}", position)) < 0:
                    break
        elif re.match(r"<[!?]|</[^A-Za-z]", text[start:start + 3]):  # a bogus comment
            position = end + 1 if (end := text.find(">", start)) >= 0 else len(text)
        elif re.match("</?[A-Za-z]", text[start:start + 3]):
            break  # a tag with no end: the parser reads the rest as part of it
        else:
            position = start + 1
    return False


def _clean_text(kind, text, where, names=frozenset()):
    """Sanitise text of a kind: html, markdown or literal (TeX or raw text, all as maths).
    names are the attachments that it may link to."""
    if kind == "html" and (_too_deep(text, False) or _too_deep(text, True)):
        raise Rejected(f"{where}: HTML nested more than {MAX_DEPTH} elements deep")
    for _ in range(MAX_PASSES):
        if kind == "html":  # with link targets as in markdown, which some renderers wrap it in
            new = _targets(CLEANER.clean(text), names)
        else:
            new = _openers(_targets(text, names), kind == "literal")
        if new == text:
            return text
        text = new
    raise Rejected(f"{where}: still changing after {MAX_PASSES} passes of the sanitiser")


def _front_matter(text, examples=False):
    """Whether text holds front matter, a YAML block that Pandoc or Quarto reads as page
    options (a script URL, files to include, ...): a line "---", then a line that is not
    blank, where the first line that is not blank or a YAML comment starts a YAML mapping.
    A BOM, HTML comments (Quarto removes them first) and quote marks (Pandoc reads a block
    in a quote) are ignored. No closing line is needed: Quarto joins the cells, so it can be
    in another one. A "---" rule has a blank line after it and a setext heading's underline
    has prose after it, so neither is front matter. If examples, as in a markdown cell, a
    block in a fenced code block that _examples finds is not. A comment left open in an
    earlier cell ends at the first "-->", so the text after it is checked too."""
    text = text.replace("\ufeff", "")
    return any(_yaml_block(part, examples) for part in (text, text.partition("-->")[2]))


def _yaml_block(text, examples):
    pieces, done = [], 0
    while (start := text.find("<!--", done)) >= 0 and (end := text.find("-->", start + 4)) >= 0:
        pieces.append(text[done:start])  # without the comment, as Quarto removes it
        done = end + 3
    lines = re.split(r"\r\n?|\n", "".join(pieces) + text[done:])
    # A comment still open runs on into a later cell, perhaps over the closing fence.
    skip = _examples(lines) if examples and "<!--" not in text[done:] else set()
    lines = [line[QUOTE.match(line).end():] for line in lines]
    for number, line in enumerate(lines[:-1]):
        if number not in skip and line.strip() == "---" and lines[number + 1].strip(" \t"):
            following = number + 1  # to the first line that is not blank or a comment
            while following < len(lines) and lines[following].strip()[:1] in ("", "#"):
                following += 1
            if following < len(lines) and MAPPING.match(lines[following]):
                return True
    return False


def _examples(lines):
    """The numbers of the lines in fenced code blocks that Quarto reads as code whatever the
    cells before leave open: the opening backtick fence names a language (```yaml), so that
    it cannot close a fence left open, and the next fence line is its closing one, with the
    same prefix and backticks (Quarto's rule, not CommonMark's)."""
    found, opening = set(), None  # the number of the opening line and its fence
    for number, line in enumerate(lines):
        if not FENCE_LINE.match(line):
            continue
        if opening and re.fullmatch(re.escape(opening[1]) + r"\s*", line):
            found.update(range(opening[0] + 1, number))
            opening = None
        else:
            opening = (number, fence[1]) if (fence := OPENING.fullmatch(line)) else None
    return found


def _describe(before, after):
    """Say which tags, attributes and link targets a change removed or neutralised."""
    def markup(text):
        return {f"<{tag.lstrip('/').lower()}>" if tag else f"{attribute.lower()}="
                for tag, attribute in MARKUP.findall(text)}

    gone = sorted(markup(before) - markup(after))
    if len(FRAGMENT.findall(after)) > len(FRAGMENT.findall(before)):
        gone.append("an unsafe link target")
    if len(DANGLING.findall(after)) > len(DANGLING.findall(before)):
        gone.append("a link to an attachment that is not kept")
    return "removed or neutralised " + ", ".join(gone) if gone else "markup rewritten"


def _join(value):
    return value if isinstance(value, str) else "".join(value)


def _lines(value, text, change, changes):
    """text as a list of lines, as nbformat writes it. value is what it was made from; if
    only its form changes, change(why) is reported."""
    if value != (lines := text.splitlines(keepends=True)) and text == _join(value):
        changes.append(change("normalised: split into lines as nbformat writes them"))
    return lines


def _controls(text, change, changes):
    """text without control characters other than tab, newlines and ANSI colours."""
    if (new := CONTROL.sub(r"\1", text)) != text:
        changes.append(change(CONTROLS_REMOVED))
    return new


def _base64(value):
    """Whether an image is base64 data."""
    try:
        base64.b64decode(re.sub(r"\s", "", _join(value)), validate=True)
    except ValueError:
        return False
    return True


def _reject_front_matter(where, *texts, examples=False):
    """Reject the notebook if any of texts, as submitted or as sanitised, has front matter."""
    if any(_front_matter(text, examples) for text in texts):
        raise Rejected(f"{where}: front matter, a YAML block that renderers read as options; "
                       "add a blank line after the ---, use *** for a horizontal rule, or put "
                       "an example in a fenced code block that names its language (```yaml)")


def _sanitise_bundle(bundle, cell, output, changes):
    kept = {}
    for mime, value in bundle.items():
        why = None
        if "javascript" in mime or "ecmascript" in mime:
            why = "removed: script"
        elif mime == "image/svg+xml":
            why = "removed: SVG can carry script"
        elif mime not in MIME_TYPES:  # before reading the value, which can be any JSON
            why = "removed: not an allowed output type"
        elif mime in IMAGE_TYPES:
            why = None if _base64(value) else "removed: not base64 image data"
        else:
            change = partial(Change, cell, output, mime)
            text = _controls(_join(value), change, changes)
            if mime in KINDS and (new := _clean_text(KINDS[mime], text, f"cell {cell}")) != text:
                why = "removed: nothing left" if not new.strip() else \
                    f"sanitised: {_describe(text, new)}"
                text = new
            if mime in ("text/markdown", "text/latex"):  # Quarto puts them in its markdown
                _reject_front_matter(f"cell {cell}, output {output}, {mime}", _join(value), text)
            value = _lines(value, text, change, changes)
        if why:
            changes.append(Change(cell, output, mime, why))
        if not why or why.startswith("sanitised"):
            kept[mime] = value
    return kept


def _sanitise_output(output, cell, number, changes):
    """The sanitised output, or None if nothing is left of it."""
    if "data" in output:  # display_data and execute_result
        if not (data := _sanitise_bundle(output["data"], cell, number, changes)):
            changes.append(Change(cell, number, "output", "removed: nothing left"))
            return None
        gone = output["data"].keys() - data.keys()
        return {**output, "data": data, "metadata": {
            key: value for key, value in output["metadata"].items() if key not in gone}}
    if output["output_type"] == "stream":
        change = partial(Change, cell, number, "text")
        text = _controls(_join(output["text"]), change, changes)
        return {**output, "text": _lines(output["text"], text, change, changes)}
    if output["output_type"] == "error":
        new = {key: CONTROL.sub(r"\1", output[key]) for key in ("ename", "evalue")}
        new["traceback"] = [CONTROL.sub(r"\1", line) for line in output["traceback"]]
        if any(new[key] != output[key] for key in new):
            changes.append(Change(cell, number, "error", CONTROLS_REMOVED))
            return {**output, **new}
    return output


def _sanitise_cell(cell, index, changes):
    cell = dict(cell)
    submitted = source = _join(cell["source"])
    if cell["cell_type"] == "code":
        if CELL_OPTION.match(source) or SHORTCODE.search(source):
            raise Rejected(f"cell {index}: a Quarto cell option (#|) or shortcode in code")
        outputs = [_sanitise_output(output, index, number, changes)
                   for number, output in enumerate(cell["outputs"])]
        cell["outputs"] = [output for output in outputs if output is not None]
    else:
        attachments = {}
        for name, bundle in cell.get("attachments", {}).items():
            kept = {mime: value for mime, value in bundle.items()
                    if mime in IMAGE_TYPES and _base64(value)}
            for mime in sorted(bundle.keys() - kept.keys()):
                changes.append(Change(index, None, "attachments",
                                      f"removed {name} ({mime}): not a base64 PNG, JPEG or GIF"))
            if kept:
                attachments[name] = kept
            elif not bundle:
                changes.append(Change(index, None, "attachments", f"removed {name}: no data"))
        if "attachments" in cell:
            cell["attachments"] = attachments
        kind = "markdown"
        if cell["cell_type"] == "raw":  # HTML, or else anything a renderer may pass on
            kind = "html" if cell["metadata"].get("raw_mimetype") == "text/html" else "literal"
        names = frozenset(attachments)
        if (new := _clean_text(kind, source, f"cell {index}", names)) != source:
            changes.append(Change(index, None, "source", f"sanitised: {_describe(source, new)}"))
            source = new
        _reject_front_matter(f"cell {index}", submitted, source, examples=kind == "markdown")
    cell["source"] = _lines(cell["source"], source, partial(Change, index, None, "source"), changes)
    return cell


def sanitise(nb):
    """Return a sanitised copy of nb, a valid nbformat 4 notebook, and a list of Changes.

    nb is not changed; the copy may share unchanged parts with it. Raise Rejected if the
    notebook cannot be sanitised.
    """
    changes, metadata = [], nb["metadata"]
    if "widgets" in metadata:
        metadata = {key: value for key, value in metadata.items() if key != "widgets"}
        changes.append(Change(None, None, "metadata.widgets", "removed: widget state"))
    cells = [_sanitise_cell(cell, index, changes) for index, cell in enumerate(nb["cells"])]
    return {**nb, "metadata": metadata, "cells": cells}, changes


def dumps(nb):
    """The text of a notebook file, laid out as nbformat writes it."""
    return json.dumps(nb, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def sanitise_file(path):
    """Return the sanitised notebook at path, or None if it is rejected, and Problems."""
    where = str(path)

    def problem(message):
        return Problem("sanitise", where, message)

    if path.is_symlink() or not path.is_file():
        return None, [problem("rejected: not a regular file")]
    if (size := path.stat().st_size) > MAX_NOTEBOOK_BYTES:
        return None, [problem(f"rejected: {size:,} bytes; the limit is {MAX_NOTEBOOK_BYTES:,}")]
    nb, problems = load_notebook(path.read_bytes(), where)
    if problems:
        return None, [problem(f"rejected: {each.message}") for each in problems]
    try:
        clean, changes = sanitise(nb)
    except Rejected as error:
        return None, [problem(f"rejected: {error}")]
    except MemoryError:  # over sanitise_bounded's limit
        return None, [problem(f"rejected: {TOO_COMPLEX}")]
    except Exception as error:  # a backstop, such as RecursionError
        return None, [problem(f"rejected: could not be sanitised: {type(error).__name__}")]
    return clean, [problem(str(change)) for change in changes]


def sanitise_bounded(path, time_limit=TIME_LIMIT, memory_limit=MEMORY_LIMIT):
    """sanitise_file(path), run in a child process with time_limit seconds of wall-clock time
    and memory_limit bytes of address space (on Linux; elsewhere only the time limit applies, as
    the memory limit cannot always be set). A notebook over either limit, or whose child is
    killed by a signal, is rejected as too complex to check; any other failure of the child
    as an internal error. Code that sanitises a submitted notebook, notes-sanitise and the
    ingestion step alike, calls this, not sanitise or sanitise_file, so that no notebook can
    stall it. The child runs this package's code, and its result comes back as JSON."""
    command = [sys.executable, "-P", "-c", CHILD, str(Path(__file__).resolve().parents[1]),
               os.fspath(path), str(time_limit), str(int(memory_limit))]
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, timeout=time_limit, check=False)
    except subprocess.TimeoutExpired:  # run has killed the child
        result = None
    if result is None or result.returncode < 0 or result.returncode == OUT_OF_MEMORY:
        return None, [Problem("sanitise", str(path), f"rejected: {TOO_COMPLEX}")]
    if result.returncode:
        return None, [Problem("sanitise", str(path), "rejected: could not be sanitised "
                              f"(internal error, exit code {result.returncode})")]
    try:
        clean, problems = json.loads(result.stdout)
    except (ValueError, RecursionError):  # such as JSON nested deeper than json can read
        return None, [Problem("sanitise", str(path), "rejected: could not be sanitised "
                              "(internal error, unreadable result)")]
    return clean, [Problem(*problem) for problem in problems]


def _child():
    """The child process of sanitise_bounded: sys.argv holds the package root, the path, the
    time limit and the memory limit."""
    path, seconds, memory = sys.argv[2], math.ceil(float(sys.argv[3])) + 1, int(sys.argv[4])
    try:  # Linux, as in the workflow. Elsewhere only the time limit may apply.
        import resource
    except ImportError:
        resource = None
    # No core file if it dies; CPU time in case the parent dies first; then memory. Each is
    # set on its own, never above a limit already in force, so one that fails cannot stop the
    # others.
    for name, value in (("RLIMIT_CORE", 0), ("RLIMIT_CPU", seconds), ("RLIMIT_AS", memory)):
        try:
            kind = getattr(resource, name)
            soft = resource.getrlimit(kind)[0]  # never above the hard limit
            if soft != resource.RLIM_INFINITY:
                value = min(value, soft)
            resource.setrlimit(kind, (value, value))
        except (AttributeError, ValueError, OSError):
            pass
    try:
        clean, problems = sanitise_file(Path(path))
        print(json.dumps([clean, [[each.rule, each.path, each.message] for each in problems]]))
    except MemoryError:
        os._exit(OUT_OF_MEMORY)


def _print(problems):
    """Print at most MAX_PROBLEMS problems, then say how many more there are."""
    for problem in problems[:MAX_PROBLEMS]:
        print(problem)
    if len(problems) > MAX_PROBLEMS:
        print(f"{problems[0].path}: and {len(problems) - MAX_PROBLEMS} more")


def _limit(most):
    """An argparse type: a number more than 0 and at most most."""
    def limit(text):
        if not 0 < (value := float(text)) <= most:
            raise argparse.ArgumentTypeError(f"{text!r} is not more than 0 and at most {most:,}")
        return value

    return limit


def _in_folders(path, slugs):
    """Whether path is in a folder notebooks/<slug>, wherever that is, for a slug in slugs."""
    parts = Path(os.path.abspath(path)).parts
    return any(parts[index] == "notebooks" and parts[index + 1] in slugs
               for index in range(len(parts) - 1))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="notes-sanitise",
        description="Check that notebooks need no sanitising, or write a sanitised copy. "
                    "Exit status: 0 nothing to change, 1 changes or a rejection, 2 misuse.",
    )
    parser.add_argument("paths", nargs="+", metavar="PATH",
                        help="a notebook, or a folder whose *.ipynb files are checked")
    parser.add_argument("--write", metavar="OUTPUT",
                        help="write the sanitised notebook to OUTPUT, a new file")
    parser.add_argument("--changed", metavar="FILE", help="a file of the paths a pull request "
                        "changes, as git diff --name-only --no-renames -z lists them; only "
                        "notebooks in the folders notebooks/<slug> that it lists a path in are "
                        "checked")
    parser.add_argument("--time-limit", type=_limit(86_400), default=TIME_LIMIT, metavar="SECONDS",
                        help=f"the time each notebook may take (default {TIME_LIMIT})")
    parser.add_argument("--memory-limit", type=_limit(64_000), default=MEMORY_LIMIT // 10**6,
                        metavar="MB", help="the memory each notebook may take, in MB "
                                           f"(default {MEMORY_LIMIT // 10**6})")
    args = parser.parse_args(argv)
    bounded = partial(sanitise_bounded, time_limit=args.time_limit,
                      memory_limit=args.memory_limit * 10**6)
    for name in args.paths:
        if not os.path.lexists(name):
            parser.error(f"{name}: no such file or folder")

    if args.write:
        if args.changed:
            parser.error("--write: not with --changed")
        if len(args.paths) > 1 or os.path.isdir(args.paths[0]):
            parser.error("--write: give one notebook")
        if os.path.lexists(args.write):
            parser.error(f"--write: {args.write} already exists")
        clean, problems = bounded(Path(args.paths[0]))
        _print(problems)
        if clean is None:
            return 1
        try:
            with open(args.write, "x", encoding="utf-8") as file:
                file.write(dumps(clean))
        except OSError as error:
            parser.error(f"--write: {error}")
        print(f"Wrote {args.write}: {len(problems)} change(s).")
        return 0

    paths = []
    for name in args.paths:
        path = Path(name)
        paths += sorted(path.rglob("*.ipynb")) if path.is_dir() and not path.is_symlink() \
            else [path]
    if args.changed:
        touched = {entry.split("/")[1] for entry in _paths(parser, args.changed)
                   if entry.startswith("notebooks/")}
        paths = [path for path in paths if _in_folders(path, touched)]
        if not paths:
            print("No notebook in a folder that the pull request changes: nothing to check.")
            return 0
    if not paths:
        print(f"No notebooks in {', '.join(args.paths)}: nothing to check.")
        return 0
    failed = 0
    for path in paths:
        problems = bounded(path)[1]
        _print(problems)
        failed += bool(problems)
    if failed:
        print(f"{failed} of {len(paths)} notebook(s) would be changed or are rejected.")
        return 1
    print(f"{len(paths)} notebook(s) checked: nothing to change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
