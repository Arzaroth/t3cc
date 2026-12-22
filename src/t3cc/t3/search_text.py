"""What T3 Code's search indexes for a message, computed the way its messageSearchIndex does."""

import re

MARKDOWN_LINK = re.compile(
    r"(!?\[)((?:[^\[\]\n]|\[[^\[\]\n]*\])*)"
    r"(\]\((?:<(?:\\.|[^<>\\\n])*>|(?:\\\S|[^()\s\\]|\([^()\s]*\))*)"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\((?:\\.|[^()\\\n])*\)))?[ \t]*\))"
)
LABEL_ESCAPE = re.compile(r"\\([\\*_~&])|&#9(1|3);")


def _readable_label(link: re.Match[str]) -> str:
    label = link[2]
    decoded = LABEL_ESCAPE.sub(lambda m: m[1] or ("[" if m[2] == "1" else "]"), label)
    return link[0] if decoded == label else decoded


def readable_search_text(text: str) -> str | None:
    readable = MARKDOWN_LINK.sub(_readable_label, text)
    return None if readable == text else readable
