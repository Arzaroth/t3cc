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
        (r"[a\.b\-c](u)", "a.b-c"),
        (r"[![\_logo](i.png) \_docs](u)", "_logo _docs"),
        (r"[\_out [\_in](u)](v)", r"[\_out _in](v)"),
        (r"[`\_code` \_x](u)", r"`\_code` _x"),
        (r"[``a` \_x](u)", "``a` _x"),
        (r"`[\_x](u)`", None),
        (r"[\_x](<>)", "_x"),
        (r"[\_x](<a> 'it\'s')", "_x"),
        (r"[\_x](<a>b)", None),
        (r"[\_x](a (t) )", "_x"),
        (r"[\_x](a 't)", None),
        (r"[\_x](a t)", None),
        (r"[\_x](a\b)", "_x"),
        (r"[\_x](a(b)", None),
        (r"[\_x](a", None),
        ("[\\_x](a\n)", None),
        (r"[\_x](" + "(" * 33 + ")" * 33 + ")", None),
        (r"] [\_x](u)", "] _x"),
    ],
)
def test_readable_search_text(text, readable):
    assert readable_search_text(text) == readable
