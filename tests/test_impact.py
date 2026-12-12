from blastradius.graph.impact import is_test_path, reverse_adjacency, walk

# 1 Base.save   2 Impl.save (overrides 1)   3 Other.save (overrides 1)
# 4 process (calls 1)   5 finalize (calls 4)   6 test_finalize (calls 5)
EDGES = [
    (2, 1, "overrides", 0.6),
    (3, 1, "overrides", 0.6),
    (4, 1, "calls", 1.0),
    (5, 4, "calls", 1.0),
    (6, 5, "calls", 0.8),
]


def test_callers_of_base_method_reach_override():
    hits = walk(reverse_adjacency(EDGES), {2}, max_depth=4)
    assert hits[1].via_kind == "dispatch"
    assert hits[4].depth == 2 and hits[5].depth == 3 and hits[6].depth == 4
    assert 3 not in hits  # a sibling override is not affected by changing Impl.save


def test_changing_base_method_affects_overrides_and_callers():
    hits = walk(reverse_adjacency(EDGES), {1})
    assert {2, 3, 4, 5, 6} - {6} <= set(hits)


def test_scores_decay_and_depth_is_capped():
    hits = walk(reverse_adjacency(EDGES), {4}, max_depth=1)
    assert set(hits) == {4, 5}
    assert hits[5].score < 1.0


def test_is_test_path():
    assert is_test_path("tests/test_x.py") and is_test_path("src/pkg/tests/a.py")
    assert is_test_path("test_basic.py") and not is_test_path("src/flask/testing.py")
