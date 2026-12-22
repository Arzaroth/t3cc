import pytest

from t3cc.t3.search_text import readable_search_text


@pytest.mark.parametrize(
    ("text", "readable"),
    [
        ("plain text", None),
        ("[docs](https://example.com)", None),
        (r"see [\_\_init\_\_.py](src/__init__.py)", "see __init__.py"),
        (r"![a\*b](<img path.png> 'title')", "a*b"),
        (r"[&#91;x&#93; \~ \& \\](a\(b\))", "[x] ~ & \\"),
        (r"[\_ok](a(b)c) and [\_one](u) [\_two](v)", "_ok and _one _two"),
        ("[\\_\nnope](u)", None),
    ],
)
def test_readable_search_text(text, readable):
    assert readable_search_text(text) == readable
