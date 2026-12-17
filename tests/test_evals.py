from blastradius.evals import metrics as m
from blastradius.evals.cases import changed_symbols, parse_hunks

DIFF = """\
diff --git a/pkg/a.py b/pkg/a.py
--- a/pkg/a.py
+++ b/pkg/a.py
@@ -10,2 +10,3 @@ def f():
@@ -30,0 +32,4 @@ class C:
@@ -40 +45 @@ def g():
diff --git a/pkg/new.py b/pkg/new.py
--- /dev/null
+++ b/pkg/new.py
@@ -0,0 +1,5 @@
"""


def test_parse_hunks_uses_old_side_and_skips_new_files():
    assert parse_hunks(DIFF) == {"pkg/a.py": [(10, 11), (30, 30), (40, 40)]}


def test_changed_symbols_picks_innermost():
    syms = [{"id": 1, "start_line": 1, "end_line": 50},    # class
            {"id": 2, "start_line": 5, "end_line": 12},    # method
            {"id": 3, "start_line": 14, "end_line": 20}]   # method
    assert changed_symbols(syms, [(10, 11)]) == {2}
    assert changed_symbols(syms, [(11, 15)]) == {2, 3}
    assert changed_symbols(syms, [(30, 30)]) == {1}
    assert changed_symbols(syms, [(60, 61)]) == set()


def test_metrics():
    ranked, truth = ["a", "b", "c"], {"b", "z"}
    assert m.hit_at(ranked, truth, 1) == 0 and m.hit_at(ranked, truth, 2) == 1
    assert m.recall_at(ranked, truth, 3) == 0.5
    assert m.reciprocal_rank(ranked, truth) == 0.5
    assert m.rrf(["a", "b"], ["b"])[0] == "b"
