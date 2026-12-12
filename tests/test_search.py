from blastradius.search.embed import MAX_CHARS, symbol_text
from blastradius.search.hybrid import query_terms


def test_query_terms_split_identifiers_and_drop_stopwords():
    assert query_terms("Where is the maxRedirects check in follow_redirects?") == [
        "max", "redirects", "check", "follow"]
    assert query_terms("HTTP2 Client") == ["http2", "client"]
    assert query_terms("is the of") == []


def test_symbol_text_includes_summary_and_is_capped():
    row = {"kind": "method", "qualified_name": "a.B.c", "summary": "Does c.", "code": "x" * 5000}
    text = symbol_text(row)
    assert text.startswith("method a.B.c\nDoes c.\n")
    assert len(text) == MAX_CHARS
