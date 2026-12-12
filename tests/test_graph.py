"""Call resolution in the dependency graph, on a small synthetic package."""
from blastradius.graph.build import Resolver, Sym, compute_edges
from blastradius.ingest.ast_chunker import parse_python

FILES = {
    "pkg/__init__.py": "from .core import Engine\nfrom .state import current\n",
    "pkg/core.py": '''
class Helper:
    def go(self):
        pass

class Base:
    def run(self):
        return self.step()

    def step(self):
        return 1

class Engine(Base):
    helper_cls = Helper

    def __init__(self):
        self.helper = Helper()

    def step(self):
        return super().step()

    def start(self):
        h = Helper()
        h.go()
        self.helper_cls()
        self.helper.go()
        return make()

def make() -> "Engine":
    return Engine()
''',
    "pkg/state.py": "from .core import Engine\n\ncurrent: Engine = object()\n",
    "tests/conftest.py": '''
import pytest
from pkg.core import make

@pytest.fixture
def engine():
    e = make()
    yield e
''',
    "tests/test_engine.py": '''
import pkg

def test_start(engine):
    engine.start()

def test_global():
    pkg.current.run()
''',
}


def _resolver() -> Resolver:
    files, syms, next_id = [], [], 1
    for path, src in FILES.items():
        pf = parse_python(path, src.encode())
        files.append({"path": path, "module": pf.module, "globals": pf.globals,
                      "imports": [i.__dict__ for i in pf.imports]})
        for s in pf.symbols:
            syms.append(Sym(next_id, s.qualified_name, s.kind, s.name, s.parent_qualified_name,
                            pf.module, path, s.calls, s.bases, s.meta))
            next_id += 1
    return Resolver(syms, files)


def _edges() -> set[tuple[str, str, str]]:
    res = _resolver()
    by_id = {s.id: s.qn for s in res.syms}
    edges, _ = compute_edges(res)
    return {(by_id[a], by_id[b], k) for (a, b, k) in edges}


def test_resolution():
    e = _edges()
    expected = {
        ("pkg.core.Engine", "pkg.core.Base", "inherits"),
        ("pkg.core.Engine.step", "pkg.core.Base.step", "overrides"),
        ("pkg.core.Engine.step", "pkg.core.Base.step", "calls"),        # super().step()
        ("pkg.core.Base.run", "pkg.core.Base.step", "calls"),           # self.step()
        ("pkg.core.Engine.start", "pkg.core.Helper", "calls"),          # Helper()
        ("pkg.core.Engine.start", "pkg.core.Helper.go", "calls"),       # h.go(), self.helper.go()
        ("pkg.core.Engine.start", "pkg.core.make", "calls"),
        ("pkg.core.make", "pkg.core.Engine.__init__", "calls"),         # instantiation runs __init__
        ("tests.test_engine.test_start", "tests.conftest.engine", "fixture"),
        ("tests.test_engine.test_start", "pkg.core.Engine.start", "calls"),  # fixture -> make() -> Engine
        ("tests.test_engine.test_global", "pkg.core.Base.run", "calls"),     # pkg.current via re-export
    }
    assert expected <= e, expected - e


def test_class_attribute_call():
    res = _resolver()
    assert res.resolve_callee("pkg.core.Engine.start", "self.helper_cls")[0] == "pkg.core.Helper"


def test_no_edges_to_external_code():
    res = _resolver()
    assert res.resolve_callee("tests.conftest.engine", "pytest.fixture") is None
    assert res.fallback("tests.conftest.engine", "pytest.raises") == []
