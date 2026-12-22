"""What T3 Code's search indexes for a message, computed the way its messageSearchIndex does."""

import re
import unicodedata
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass

LABEL_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])|&#9(1|3);")
BACKTICKS = re.compile(r"`+")
MARKUP = re.compile(r"\\[^\r\n]|[\r\n]|`+|!?\[|\]", re.S)
LINE_END = re.compile(r"[\r\n]")
LINK_SPACE_END = re.compile(r"[^ \t\r\n\f\v]|\n[ \t\r]*\n")
ANGLE_END = re.compile(r"\\[\\<>]|[<>\r\n]")
TITLE_ENDS = {
    '"': re.compile(r'\\[\\"]|"|\n[ \t\r]*\n'),
    "'": re.compile(r"\\[\\']|'|\n[ \t\r]*\n"),
    "(": re.compile(r"\\[\\()]|[()]|\n[ \t\r]*\n"),
}
BARE_DESTINATION_END = re.compile(r"[\x01-\x20\x7f()\\]")
MAX_BARE_DESTINATION_PAREN_DEPTH = 32

CJK_LETTER = "\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
CJK_PAIRS = re.compile(f"(?=([{CJK_LETTER}]{{2}}))")
MAY_HOLD_CJK = re.compile("[\u1100-\U0010ffff]")


def _run_ends(text: str, delimiter: re.Pattern[str]) -> Callable[[int], int]:
    """Find the next delimiter from a position, skipping escape pairs, without rescanning a run already crossed."""
    run_start = run_end = -1

    def end(start: int) -> int:
        nonlocal run_start, run_end
        if not run_start <= start <= run_end:
            match = delimiter.search(text, start)
            while match and len(match[0]) == 2 and match[0][0] == "\\":
                match = delimiter.search(text, match.end())
            run_start, run_end = start, match.start() if match else len(text)
        return run_end

    return end


def _link_tails(text: str) -> Callable[[int], int | None]:
    space_end = _run_ends(text, LINK_SPACE_END)
    title_space_end = _run_ends(text, LINK_SPACE_END)
    title_ends = {quote: _run_ends(text, delimiter) for quote, delimiter in TITLE_ENDS.items()}

    def tail(start: int) -> int | None:
        end = space_end(start)
        quote = text[end : end + 1]
        if quote == ")":
            return end + 1
        if end == start or quote not in title_ends:
            return None
        quote_end = title_ends[quote](end + 1)
        if text[quote_end : quote_end + 1] != (")" if quote == "(" else quote):
            return None
        close = title_space_end(quote_end + 1)
        return close + 1 if text[close : close + 1] == ")" else None

    return tail


def _bare_destination_end(text: str, start: int) -> int | None:
    depth, position = 0, start
    while True:
        match = BARE_DESTINATION_END.search(text, position)
        index = match.start() if match else len(text)
        char = text[index : index + 1]
        position = index + 1
        if char == "\\":
            if text[index + 1 : index + 2] in ("(", ")", "\\"):
                position = index + 2
        elif char == "(":
            if depth == MAX_BARE_DESTINATION_PAREN_DEPTH:
                return None
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        else:
            return None if depth else index


def _link_ends(text: str) -> Callable[[int], int | None]:
    """Where the `(destination "title")` opening at a position ends."""
    space_end = _run_ends(text, LINK_SPACE_END)
    angle_end = _run_ends(text, ANGLE_END)
    angle_tail, bare_tail = _link_tails(text), _link_tails(text)

    def end(start: int) -> int | None:
        href = space_end(start + 1)
        if text[href : href + 1] == "<":
            closing = angle_end(href + 1)
            if closing > href + 1 and text[closing : closing + 1] == ">":
                tail = angle_tail(closing + 1)
                if tail is not None:
                    return tail
        bare = _bare_destination_end(text, href)
        if bare is None or (text[href : href + 1] == "<" and text[href:bare] != "<>"):
            return None
        return bare_tail(bare)

    return end


@dataclass(frozen=True)
class _Token:
    text: str
    raw: bool = True


@dataclass
class _Bracket:
    is_link: bool
    token: int
    active: bool = True


class _LineBackticks:
    """The backtick runs of one line, by length."""

    def __init__(self, text: str, start: int, end: int):
        self.runs: dict[int, list[int]] = {}
        for run in BACKTICKS.finditer(text, start, end):
            self.runs.setdefault(len(run[0]), []).append(run.start())

    def closing(self, ticks: int, start: int) -> int | None:
        positions = self.runs.get(ticks, [])
        found = bisect_left(positions, start)
        return positions[found] if found < len(positions) else None


def _decode_label(label: str) -> str:
    return LABEL_ESCAPE.sub(lambda m: m[1] or ("[" if m[2] == "1" else "]"), label)


def readable_search_text(text: str) -> str | None:
    """The text with links and images replaced by their labels, or None when no label held an escape."""
    if "[" not in text or "](" not in text:
        return None
    line_end, link_end = _run_ends(text, LINE_END), _link_ends(text)
    tokens: list[_Token] = []
    brackets: list[_Bracket] = []
    backticks: _LineBackticks | None = None
    decoded_label = False
    copied = position = 0

    def flush(end: int, resume: int) -> None:
        nonlocal copied, position
        if end > copied:
            tokens.append(_Token(text[copied:end]))
        copied = position = resume

    while match := MARKUP.search(text, position):
        found, start, position = match[0], match.start(), match.end()
        if found in ("\n", "\r"):
            brackets.clear()
            backticks = None
        elif found[0] == "`":
            backticks = backticks or _LineBackticks(text, position, line_end(position))
            closing = backticks.closing(len(found), position)
            if closing is not None:
                flush(start, closing + len(found))
                tokens.append(_Token(text[start:position], raw=False))
        elif found in ("[", "!["):
            flush(start, position)
            brackets.append(_Bracket(found == "[", len(tokens)))
            tokens.append(_Token(found))
        elif found == "]" and brackets:
            flush(start, position)
            bracket = brackets.pop()
            end = link_end(position) if bracket.active and text[position : position + 1] == "(" else None
            if end is None or end > line_end(position):
                tokens.append(_Token(found))
                continue
            label = ""
            for token in tokens[bracket.token + 1 :]:
                decoded = _decode_label(token.text) if token.raw else token.text
                decoded_label = decoded_label or decoded != token.text
                label += decoded
            tokens[bracket.token :] = [_Token(label, raw=False)]
            copied = position = end
            if bracket.is_link:
                for outer in brackets:
                    outer.active = outer.active and not outer.is_link
    flush(len(text), len(text))
    return "".join(token.text for token in tokens) if decoded_label else None


def cjk_search_pairs(text: str) -> str | None:
    """Every two adjacent CJK letters of the text, each pair once, or None when it holds none."""
    if not MAY_HOLD_CJK.search(text):
        return None
    pairs = dict.fromkeys(CJK_PAIRS.findall(unicodedata.normalize("NFC", text)))
    return " ".join(pairs) or None
