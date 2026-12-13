"""Sanitise notebooks so that they cannot run script in a reader's browser (design, section 7).

``notes-sanitise PATH...`` checks notebooks, or folders searched for *.ipynb, and exits 1 if
the sanitiser would change any of them or rejects one. ``notes-sanitise --write OUTPUT
NOTEBOOK`` writes the sanitised notebook to OUTPUT, a new file. Each change is printed as a
line: the cell, the output, the MIME type or field, what was removed and why.

The rules are allowlists:

- An output keeps only the types in MIME_TYPES, and an image only if it is base64 text.
  Everything else is removed, and the output keeps its other representations: JavaScript,
  widget views, Plotly, Bokeh, Vega, JSON, SVG (it can carry script) and unknown types. An
  output with nothing left is removed. Output metadata for a removed type goes with it.
- text/html, and raw cells whose raw_mimetype is text/html, are cleaned by nh3 to TAGS and
  ATTRIBUTES, with links to http, https, mailto or relative addresses. An img src may also
  be a PNG, JPEG or GIF data URL or a cell attachment. No style, class or id is kept, so CSS
  loads nothing.
  Markdown link targets in it are treated as below, in case a renderer reads it as markdown.
- Markdown (cells and text/markdown outputs), text/latex and other raw cells are changed
  only where needed, so that ordinary markdown, maths and code stay as written. A "<" that
  could open a tag is kept if it opens an allowed tag that nh3 leaves as it is, an allowed
  end tag, a comment or declaration with no "<" inside, an http, https or mailto autolink,
  or nothing however it is read (as in $x<y$: see _harmless). Otherwise, outside code and
  maths, a complete tag becomes what nh3 makes of it (nothing if it is not allowed) and a
  comment is removed; any other "<" gets a space after it, which no parser reads as a tag.
  A link or image target with a scheme other than http, https, mailto, attachment or an
  image data URL gets a "#" in front, which makes it a fragment. Each of these is safe
  however a renderer reads code, maths and HTML; code and maths are found only to choose.
  A "<" and a scheme that is not allowed, which Pandoc links however the rest is written,
  gets the space too. Schemes are read as browsers and Pandoc read them: after removing
  character references, tabs, newlines, "\\" and leading spaces, Unicode ones included.
- The renderer is not chosen (QuantEcon/project-notes#43), so markdown is made safe for both
  Quarto (Pandoc markdown) and mystmd. Their extension syntax is neutralised with a "\\" or a
  character reference, since a Notes submission keeps its metadata in meta.yml: Pandoc
  attributes ({...} after "]", ")", "`", whitespace or "\\\\"), fence lines with a "{"
  (attributes, raw blocks and every MyST directive, include among them), ":::" fences, MyST
  roles, Quarto shortcodes ({{< and {{%), front matter ("---" becomes "***", also a rule),
  bare javascript: URLs and the TeX commands in EXTENSIONS. No directive or role is allowed.
- Metadata keeps only the keys that renderers do not read as options or write into HTML:
  NOTEBOOK_METADATA (so widget state goes) and CELL_METADATA with plain values, a raw cell
  format in RAW_FORMATS, and image sizes. A stream other than stdout or stderr is removed,
  as Quarto writes its name into HTML. A cell attachment keeps only PNG, JPEG and GIF images
  with plain file names, which Quarto writes as files.
- Code is shown as code, but Quarto reads "#|" options in it and expands shortcodes in code,
  streams and text/plain. Code with either rejects the notebook, as does a kernel or
  language name that is not plain (Quarto writes it into code fences); shortcodes in streams
  and text/plain are neutralised. A line of backticks in a stream, text/plain, an error,
  HTML or LaTeX, which would end the fence Quarto puts it in, is spaced out.

A text is sanitised again until it stops changing. One still changing after MAX_PASSES
passes rejects the notebook, as does a file that notes-validate rejects as a notebook.
Notebook content is never executed, imported or evaluated, and no network is used.

A clean notebook is unchanged: sanitise returns no changes and a notebook equal to it as
JSON, which dumps writes as nbformat does. Sanitising twice changes nothing more than once.
"""

from __future__ import annotations

import argparse
import base64
import bisect
import html
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import nh3

from notes_tools.validate import MAX_NOTEBOOK_BYTES, MAX_PROBLEMS, Problem, load_notebook

IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif"})
MIME_TYPES = IMAGE_TYPES | {"text/plain", "text/latex", "text/markdown", "text/html"}
TAGS = frozenset("""
    a abbr b blockquote br caption center cite code col colgroup dd del details div dl dt em
    figcaption figure h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q s samp small span
    strike strong sub summary sup table tbody td tfoot th thead tr tt u ul var wbr""".split())
ATTRIBUTES = {
    "*": {"lang", "title"},
    "a": {"href"},
    "img": {"align", "alt", "height", "src", "width"},
    "td": {"align", "colspan", "rowspan"},
    "th": {"align", "colspan", "rowspan", "scope"},
    "col": {"span"},
    "colgroup": {"span"},
    "ol": {"start"},
    **{tag: {"align"} for tag in ("div", "p", "table", "tr")},
}
RAW_FORMATS = {"text/plain", "text/latex", "latex", "text/markdown", "markdown", "text/html",
               "html"}
KINDS = {"text/html": "html", "text/markdown": "markdown", "text/latex": "literal",
         "text/plain": "plain"}
NOTEBOOK_METADATA = {"kernelspec", "language_info"}  # mystmd reads other keys as front matter
# Quarto reads other cell metadata keys as cell options or writes them into HTML attributes.
CELL_METADATA = {"collapsed", "scrolled", "jupyter", "tags", "editable", "deletable",
                 "slideshow", "execution", "ExecuteTime"}
PLAIN = re.compile(r"[^\\'\"{}<>\x00-\x1f]*")  # a metadata string that no renderer reads as syntax
LANGUAGE = re.compile(r"[\w+#.-]*")
STREAMS = {"stdout", "stderr"}
ATTACHMENT_NAME = re.compile(r"\w[\w .-]*\.(?:png|jpe?g|gif)", re.I)  # Quarto writes it as a file
MAX_PASSES = 5
VOID = frozenset({"br", "col", "hr", "img", "wbr"})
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
TARGET_TEXT = {False: re.compile(r"[^ <>]{0,100}"),  # up to a space
               True: re.compile(r"[^<>]{0,100}")}  # in <...>, up to the ">"
FRAGMENT = re.compile(r"\][(:]\s*+<?#")  # a target made a fragment
# Delimiters of code spans, fenced code and maths.
DELIMITER = re.compile(r"""^[ ]{0,3}(?P<fence>`{3,}|~{3,})|\\[\\$`]|(?P<ticks>`+)
    |(?P<maths>\$\$?|\\[(\[]|\\[)\]]|\\(?:begin|end)\{[^{}\n]{1,40}\})""", re.M | re.X)
CLOSER = {"$": "$", "$$": "$$", "\\(": "\\)", "\\[": "\\]"}
# Quarto reads "#| key: value" lines at the top of a code cell, with the comment characters
# of any language, as options, and expands shortcodes in code, streams and plain text.
CELL_OPTION = re.compile(r"[^\w\s|\"'`]{1,3}[^\S\n]*\|")  # "#|", "//|", "--|"... on line 1
SHORTCODE = re.compile(r"\{\{(?=[<%])")
# Quarto puts streams, text/plain, errors, HTML and LaTeX in fences of ``` that are longer
# only than the backticks that start each list item, so a line of them inside can end one.
FENCE_END = re.compile(r"(?:^|(?<=\r))([ \t]*)(`{3,})", re.M)
# Markdown extensions of Pandoc (which Quarto reads) and of MyST, which Notes do not use. A
# "\" escapes the character after it in both; each neutralisation is safe in code and maths.
PREFIX = r"(?:[^\S\n]*(?:>|(?:[-*+]|\d{1,9}[.)])(?=[^\S\n])))*[^\S\n]*"  # quote and list marks
YAML_OPENER = re.compile(rf"({PREFIX})---([^\S\n]*)")  # opens front matter if no text is above
BLANK = re.compile(PREFIX)
FENCE = re.compile(rf"{PREFIX}(?:`{{3,}}|~{{3,}})")  # a "{" after it: attributes or a directive
COLONS = re.compile(rf"({PREFIX}):{{3}}")  # a Pandoc fenced div or a MyST directive
EXTENSIONS = [
    # Pandoc attributes: on images, links, spans, code, headings and link definitions, after
    # whitespace, "]", ")", "`" or an escaped "\\"
    (re.compile(r"(?<!\\)(?:(?<![^\s\])`])|(?=\\\\))((?:\\\\)*+)(?=\{\s*+(?:[#.][^\W\d_]"
                r"|-(?=[\s}])|=[\w-]|[^\W\d_][\w:.-]*+\s*=))"), r"\1\\"),
    # MyST roles: "{" and anything but "}" before "}`". Each match runs from text start or
    # a "}" to the next "}", so that the time is linear.
    (re.compile(r"(?:(?<![^}])|(?<=}`))[^}]++}`"),
     lambda found: re.sub(r"(?<!\\){(?!})", r"\\{", found.group())),
    (SHORTCODE, r"{{\\"),
    # TeX commands that make links, write CSS or load code in MathJax and KaTeX; "\ " is a space
    (re.compile(r"(?<!\\)((?:\\\\)*+)\\(?=(?:href|url|style|class|cssId|data|bbox|require"
                r"|mmlToken)(?![A-Za-z]))"), r"\1\\ "),
    (re.compile(r"(?<![A-Za-z0-9])(?:java|vb|live)script(?=:)", re.I), r"\g<0>\\"),  # bare URL
]
MARKUP = re.compile(r"""<(/?[A-Za-z][^\t\n\f\r />]*)|[\t\n\f\r /"']([A-Za-z][\w:.-]*)\s*=""")


class Rejected(Exception):
    """The notebook cannot be sanitised; the message says why."""


@dataclass(frozen=True)
class Change:
    cell: int | None  # the index of the cell, or None for the notebook's metadata
    output: int | None  # the index of the output in the cell as it was, or None
    what: str  # a MIME type, "output", "source", "attachments" or a metadata field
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
    return value


CLEANER = nh3.Cleaner(tags=set(TAGS), clean_content_tags={"script", "style"},
                      attributes=ATTRIBUTES, attribute_filter=_attribute_filter, link_rel=None,
                      url_schemes={"http", "https", "mailto", "data", "attachment"})


@lru_cache(maxsize=1024)
def _clean_tag(name, tag):
    """The start tag that nh3 makes of tag, an allowed tag named name, or "" if none."""
    cleaned = CLEANER.clean(CONTEXT.get(name, "{}").format(
        tag if name in VOID else f"{tag}</{name}>"))
    found = re.search(f'<{name}(?: [^\\s"\'>/=]+="[^"]*")*>', cleaned)
    return found.group() if found else ""


@lru_cache(maxsize=1024)
def _unsafe_target(raw):
    """Whether a link target, its first 100 characters as written, is not allowed."""
    url = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", html.unescape(raw) if "&" in raw else raw)
    cut = len(raw) == 100 and re.fullmatch("[A-Za-z0-9+.-]*", _browser_url(url))
    return bool(cut) or not _safe_url(url, image=True)


def _targets(text):
    """Put a "#" before each link or image target whose scheme is not allowed."""
    pieces, done = [], 0
    for found in TARGET.finditer(text):
        if _unsafe_target(TARGET_TEXT[found.group()[-1:] == "<"].match(text, found.end())[0]):
            pieces += [text[done:found.end()], "#"]
            done = found.end()
    return "".join(pieces) + text[done:]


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
        if (AUTOLINK.fullmatch(tag) and re.search("[:@]", name)
                and not re.search("[=\"']", tag) and _safe_url(tag[1:-1])):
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


def _extensions(text):
    """Neutralise the markdown extensions of Pandoc and MyST: a "---" that would open front
    matter becomes "***", which is also a rule; a "{" in a fence line becomes "&#123;"; a
    ":::" fence gets a "\\" before it; and EXTENSIONS."""
    lines = text.split("\n")
    for number, line in enumerate(lines):
        after = lines[number + 1] if number + 1 < len(lines) else "x"
        if ((found := YAML_OPENER.fullmatch(line)) and not BLANK.fullmatch(after)
                and (number == 0 or BLANK.fullmatch(lines[number - 1]))):
            lines[number] = f"{found[1]}***{found[2]}"
        elif found := FENCE.match(line):
            lines[number] = found.group() + line[found.end():].replace("{", "&#123;")
        elif found := COLONS.match(line):
            lines[number] = f"{found[1]}\\{line[found.end(1):]}"
    text = "\n".join(lines)
    for pattern, replacement in EXTENSIONS:
        text = pattern.sub(replacement, text)
    return text


def _clean_text(kind, text, where):
    """Sanitise text of a kind: html, markdown, literal (TeX or raw text, all as maths) or
    plain (shown as text, where Quarto still expands shortcodes)."""
    for _ in range(MAX_PASSES):
        if kind == "html":  # with link targets as in markdown, which some renderers wrap it in
            new = _ticks(SHORTCODE.sub("{&#123;", _targets(CLEANER.clean(text))))  # and {{<
        elif kind == "plain":  # shown as code
            new = _ticks(SHORTCODE.sub(r"{{\\", text))
        elif kind == "literal":
            new = _ticks(_openers(_targets(_extensions(text)), True))
        else:
            new = _openers(_targets(_extensions(text)), False)
        if new == text:
            return text
        text = new
    raise Rejected(f"{where}: still changing after {MAX_PASSES} passes of the sanitiser")


def _describe(before, after):
    """Say which tags, attributes and link targets a change removed or neutralised."""
    def markup(text):
        return {f"<{tag.lstrip('/').lower()}>" if tag else f"{attribute.lower()}="
                for tag, attribute in MARKUP.findall(text)}

    gone = sorted(markup(before) - markup(after))
    if len(FRAGMENT.findall(after)) > len(FRAGMENT.findall(before)):
        gone.append("an unsafe link target")
    return "removed or neutralised " + ", ".join(gone) if gone else \
        "markup or markdown extension syntax rewritten"


def _join(value):
    return value if isinstance(value, str) else "".join(value)


def _like(old, new):
    """new, as a string or as a list of lines like old."""
    return new if isinstance(old, str) else new.splitlines(keepends=True)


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
        elif (new := _clean_text(KINDS[mime], text := _join(value), f"cell {cell}")) != text:
            why = f"sanitised: {_describe(text, new)}" if new.strip() else "removed: nothing left"
            value = _like(value, new)
        if why:
            changes.append(Change(cell, output, mime, why))
        if not why or why.startswith("sanitised"):
            kept[mime] = value
    return kept


def _base64(value):
    """Whether an image is base64 data, which Quarto decodes (or fails to render)."""
    try:
        base64.b64decode(re.sub(r"\s", "", _join(value)), validate=True)
    except ValueError:
        return False
    return True


def _plain(value):
    """Whether a metadata value is one that no renderer reads as syntax."""
    if isinstance(value, dict):
        return all(_plain(key) and _plain(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_plain(item) for item in value)
    return value is None or isinstance(value, (bool, int, float)) or (
        isinstance(value, str) and bool(PLAIN.fullmatch(value)))


def _ticks(value):
    """value, a string or list of them, with each run of three or more backticks that starts
    a line spaced out, so that it cannot end the ``` fence that Quarto puts the text in."""
    if isinstance(value, list):
        return [_ticks(item) for item in value]
    return FENCE_END.sub(lambda found: found[1] + " ".join(found[2]), value)


def _keep(metadata, allowed, cell, output, why, changes):
    """metadata with only the keys that allowed(key, value) accepts; the others are reported."""
    kept = {key: value for key, value in metadata.items() if allowed(key, value)}
    changes += [Change(cell, output, f"metadata.{key}", why) for key in metadata if key not in kept]
    return kept


def _cell_metadata(cell_type):
    def allowed(key, value):
        if key in ("raw_mimetype", "format"):
            return cell_type == "raw" and isinstance(value, str) and value.lower() in RAW_FORMATS
        return key in CELL_METADATA and _plain(value)
    return allowed


def _output_metadata(data):
    def allowed(key, value):  # Quarto writes an image's metadata into its img tag
        return _plain(value) if "/" not in key else key in data and isinstance(value, dict) and all(
            isinstance(item, (bool, int, float)) for item in value.values())
    return allowed


def _sanitise_cell(cell, index, changes):
    cell, kind = dict(cell), "markdown"
    if cell["cell_type"] == "raw":
        # Quarto reads a raw cell as markdown unless raw_mimetype makes it HTML (or LaTeX)
        kind = "html" if cell["metadata"].get("raw_mimetype") == "text/html" else "literal"
    cell["metadata"] = _keep(cell["metadata"], _cell_metadata(cell["cell_type"]), index, None,
                             "removed: not an allowed cell metadata key or value", changes)
    if cell["cell_type"] == "code":
        if CELL_OPTION.match(source := _join(cell["source"])) or SHORTCODE.search(source):
            raise Rejected(f"cell {index}: a Quarto cell option (#|) or shortcode in code")
        outputs = []
        for number, output in enumerate(cell["outputs"]):
            if "data" in output:  # display_data and execute_result
                data = _sanitise_bundle(output["data"], index, number, changes)
                if not data:
                    changes.append(Change(index, number, "output", "removed: nothing left"))
                    continue
                output = {**output, "data": data, "metadata": _keep(
                    output["metadata"], _output_metadata(data), index, number,
                    "removed: not allowed output metadata", changes)}
            elif output["output_type"] == "stream" and output["name"] not in STREAMS:
                changes.append(Change(index, number, "output", "removed: not stdout or stderr"))
                continue  # Quarto writes the name into an attribute
            elif output["output_type"] == "stream" and (
                    new := _clean_text("plain", text := _join(output["text"]), "")) != text:
                changes.append(Change(index, number, "text", f"sanitised: {_describe(text, new)}"))
                output = {**output, "text": _like(output["text"], new)}
            elif output["output_type"] == "error" and output != (new := {**output, **{
                    key: _ticks(output[key]) for key in ("ename", "evalue", "traceback")}}):
                changes.append(Change(index, number, "error", "sanitised: a fence end spaced out"))
                output = new
            outputs.append(output)
        return {**cell, "outputs": outputs}
    source = _join(cell["source"])
    if (new := _clean_text(kind, source, f"cell {index}")) != source:
        changes.append(Change(index, None, "source", f"sanitised: {_describe(source, new)}"))
        cell["source"] = _like(cell["source"], new)
    if "attachments" in cell:
        attachments = {}
        for name, bundle in cell["attachments"].items():
            kept = {mime: value for mime, value in bundle.items() if mime in IMAGE_TYPES
                    and ATTACHMENT_NAME.fullmatch(name) and _base64(value)}
            for mime in sorted(bundle.keys() - kept.keys()):
                changes.append(Change(index, None, "attachments", f"removed {name} ({mime}): "
                                      "not a base64 PNG, JPEG or GIF image with a plain file name"))
            if kept:
                attachments[name] = kept
        cell["attachments"] = attachments
    return cell


def sanitise(nb):
    """Return a sanitised copy of nb, a valid nbformat 4 notebook, and a list of Changes.

    nb is not changed; the copy may share unchanged parts with it. Raise Rejected if the
    notebook cannot be sanitised.
    """
    for key, name in [("kernelspec", "name"), ("kernelspec", "language"),
                      ("language_info", "name")]:  # Quarto writes them into code fences
        if not LANGUAGE.fullmatch(f"{nb['metadata'].get(key, {}).get(name, '')}"):
            raise Rejected(f"metadata.{key}.{name}: not a plain language or kernel name")
    changes = []
    metadata = _keep(nb["metadata"], lambda key, value: key in NOTEBOOK_METADATA and _plain(
        value), None, None, "removed: not an allowed notebook metadata key or value", changes)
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
    except Exception as error:  # a backstop, such as RecursionError
        return None, [problem(f"rejected: could not be sanitised: {type(error).__name__}")]
    return clean, [problem(str(change)) for change in changes]


def _print(problems):
    """Print at most MAX_PROBLEMS problems, then say how many more there are."""
    for problem in problems[:MAX_PROBLEMS]:
        print(problem)
    if len(problems) > MAX_PROBLEMS:
        print(f"{problems[0].path}: and {len(problems) - MAX_PROBLEMS} more")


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
    args = parser.parse_args(argv)
    for name in args.paths:
        if not os.path.lexists(name):
            parser.error(f"{name}: no such file or folder")

    if args.write:
        if len(args.paths) > 1 or os.path.isdir(args.paths[0]):
            parser.error("--write: give one notebook")
        if os.path.lexists(args.write):
            parser.error(f"--write: {args.write} already exists")
        clean, problems = sanitise_file(Path(args.paths[0]))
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
    if not paths:
        print(f"No notebooks in {', '.join(args.paths)}: nothing to check.")
        return 0
    failed = 0
    for path in paths:
        problems = sanitise_file(path)[1]
        _print(problems)
        failed += bool(problems)
    if failed:
        print(f"{failed} of {len(paths)} notebook(s) would be changed or are rejected.")
        return 1
    print(f"{len(paths)} notebook(s) checked: nothing to change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
