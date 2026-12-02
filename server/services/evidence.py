"""Answer-evidence guard for knowledge-base retrieval.

Retrieval can surface a table of contents or a chunk that only repeats its heading.
Those rows mention titles/page numbers but carry no body text, so they must not be
used as evidence for a factual answer.  The guard is deliberately conservative: it
drops a row only when

* its section path is a table-of-contents title;
* the text left after the splitter's ``section`` prefix is empty;
* the remaining text is a TOC listing (dot leaders / page-number lines); or
* the remaining text is a bare heading that exactly repeats the section path.

Normal short facts ("年假 5 天") and table rows stay usable.  Callers may filter
search results, document excerpts, or bridge-side hits with these helpers; a
reliable probe additionally requires a non-trivial amount of body text.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# A probe answer needs actual body text, not a one-word label.  Retrieval callers
# that intentionally return short excerpts still pass through ``is_answer_evidence``;
# only the automatic-probe reliability gate uses this floor.
MIN_RELIABLE_EVIDENCE_CHARS = 8

_TOC_TITLES = frozenset(
    {"目录", "contents", "tableofcontents", "table of contents", "toc"}
)
_SECTION_SPLIT_RE = re.compile(r"\s*(?:>|›|·)\s*")
_TOC_LEADER_RE = re.compile(r"(?:[.．·…]\s*){3,}")
_PAGE_TAIL_RE = re.compile(r"(?:第\s*)?\d{1,4}\s*(?:页)?\s*$")
_TOC_ENTRY_RE = re.compile(
    r"^(?:\d+(?:\.\d+)+[.、)）]?\s*"
    r"|\d+[.、)）]\s*"
    r"|[一二三四五六七八九十百]+[、.．)）]\s*"
    r"|第[一二三四五六七八九十百\d]+[章节篇部]"
    r"|附录|参考文献|目录|contents|toc\b)",
    re.IGNORECASE,
)
_SENTENCE_PUNCT_RE = re.compile(r"[。！？；!?;]|(?<!\d)\.(?!\d)")
_COLON_RE = re.compile(r"[：:]")
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s*(.+?)\s*#*$")
_NUMBERED_HEADING_RE = re.compile(
    r"^(?:\d+(?:\.\d+)+[.、)）]?\s*"
    r"|\d+[.、)）]\s*"
    r"|[一二三四五六七八九十百]+[、.．)）]\s*"
    r"|第[一二三四五六七八九十百\d]+[章节篇部]\s*)"
)
_SPACE_RE = re.compile(r"\s+")


def _compact(value: Any) -> str:
    return _SPACE_RE.sub("", str(value or "")).casefold()


def _section_parts(section: Any) -> list[str]:
    return [part.strip(" -_") for part in _SECTION_SPLIT_RE.split(str(section or ""))
            if part.strip(" -_")]


def _section_is_toc(section: Any) -> bool:
    return any(_compact(part) in _TOC_TITLES for part in _section_parts(section))


def _body_text(content: Any, section: Any) -> str:
    """Remove the splitter's exact section prefix, keeping the body structure."""
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_section = str(section or "").strip()
    if raw_section:
        for prefix in (raw_section, raw_section.replace(" > ", " · "),
                       raw_section.replace(" · ", " > ")):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
    return text.strip()


def _nonempty_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _looks_like_toc(body: str) -> bool:
    lines = _nonempty_lines(body)
    if not lines:
        return False
    if len(lines) == 1 and _compact(lines[0]) in _TOC_TITLES:
        return True
    # A TOC row is short, has a dot leader and/or a page number at the end, and
    # normally has no sentence punctuation.  Require at least two such rows so a
    # normal numbered paragraph is not mistaken for a contents page.
    toc_rows = 0
    for line in lines:
        if _SENTENCE_PUNCT_RE.search(line):
            continue
        if len(_compact(line)) > 100:
            continue
        has_leader = bool(_TOC_LEADER_RE.search(line))
        has_page = bool(_PAGE_TAIL_RE.search(line))
        if has_leader or (has_page and _TOC_ENTRY_RE.match(line.strip())):
            toc_rows += 1
    if toc_rows >= 2 and toc_rows * 2 >= len(lines):
        return True
    # A single dot-leader line is still a TOC fragment (e.g. "一、总则 ...... 3").
    if len(lines) == 1 and _TOC_LEADER_RE.search(lines[0]) and _PAGE_TAIL_RE.search(lines[0]):
        return True
    return False


def _looks_like_bare_heading(body: str, section: Any) -> bool:
    lines = _nonempty_lines(body)
    if not lines or len(lines) > 2:
        return False
    compact = _compact(" ".join(lines))
    if not compact:
        return False
    # The chunk merely repeats a heading already present in its section path.
    if compact in {_compact(part) for part in _section_parts(section)}:
        return True

    text = " ".join(lines).strip()
    markdown = _MARKDOWN_HEADING_RE.fullmatch(text)
    if markdown is not None:
        # A Markdown heading alone, with no following sentence, is a heading.
        return len(_compact(markdown.group(1))) <= 80
    # A numbered heading ("1.2 总则", "第三章 安全") with no body sentence/colon.
    if (len(compact) <= 60 and not _SENTENCE_PUNCT_RE.search(text)
            and not _COLON_RE.search(text) and _NUMBERED_HEADING_RE.match(text)):
        return True
    return False


def is_answer_evidence(content: Any, section: Any = "") -> bool:
    """True when the row carries usable body text rather than a TOC/heading."""
    body = _body_text(content, section)
    if not body:
        return False
    if _section_is_toc(section):
        return False
    if _looks_like_toc(body):
        return False
    if _looks_like_bare_heading(body, section):
        return False
    compact = _compact(body)
    return len(compact) >= 2 and any(char.isalnum() for char in compact)


def filter_evidence(rows: Iterable[Any], *, content_key: str = "content",
                    section_key: str = "section") -> list[dict]:
    """Keep only dict rows whose content is real body evidence."""
    kept: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if is_answer_evidence(row.get(content_key), row.get(section_key) or ""):
            kept.append(row)
    return kept


def has_reliable_evidence(rows: Iterable[Any], *, content_key: str = "content",
                          section_key: str = "section",
                          min_chars: int = MIN_RELIABLE_EVIDENCE_CHARS) -> bool:
    """True when at least one usable body passage is long enough to ground a reply."""
    for row in filter_evidence(rows, content_key=content_key, section_key=section_key):
        body = _body_text(row.get(content_key), row.get(section_key) or "")
        if len(_compact(body)) >= max(1, int(min_chars)):
            return True
    return False
