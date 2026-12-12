from blastradius.ingest.git_history import parse_pr_number
from blastradius.ingest.github import extract_issue_links, is_bug


def test_parse_pr_number():
    assert parse_pr_number("Fix redirect loop (#1234)") == 1234
    assert parse_pr_number("Merge pull request #5678 from user/branch\n\nbody") == 5678
    assert parse_pr_number("fix typo") is None
    assert parse_pr_number("see #12 for context") is None
    assert parse_pr_number("") is None


def test_extract_issue_links():
    body = "Fixes #10, closes pallets/flask#11. Related to #12 and #10.\nResolved: #13"
    links = extract_issue_links(body)
    assert links == {10: "closes", 11: "closes", 12: "references", 13: "closes"}
    assert extract_issue_links(None) == {}
    assert extract_issue_links("color: #fff and url/#anchor") == {}


def test_is_bug():
    assert is_bug(["type: bug"], "Something")
    assert is_bug([], "Fix crash on empty body")
    assert not is_bug(["docs"], "Improve docs")


def test_noisy_references_dropped():
    many = " ".join(f"#{n}" for n in range(1, 30)) + " fixes #500"
    assert extract_issue_links(many) == {500: "closes"}
    assert extract_issue_links("fixes #12", author="dependabot[bot]") == {}
