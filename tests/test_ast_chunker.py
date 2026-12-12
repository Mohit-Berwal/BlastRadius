from textwrap import dedent

from blastradius.ingest.ast_chunker import module_name_for, parse_python

SRC = dedent('''\
    """Module doc."""
    import os
    import typing as t
    from . import helpers
    from ..core import Base, util as u
    from .sessions import *


    def top(x):
        """Top-level function."""
        return helpers.clean(os.path.join(x, "a"))


    class App(Base, t.Generic):
        """The app."""

        default_config = {}

        @property
        def name(self):
            return self._compute()

        def _compute(self):
            def inner():
                return secret()
            return u.slug(inner())

    if True:
        def conditional():
            pass
    ''').encode()


def test_module_name_for():
    assert module_name_for("src/flask/app.py") == "flask.app"
    assert module_name_for("httpx/_client.py") == "httpx._client"
    assert module_name_for("src/flask/__init__.py") == "flask"


def test_symbols_and_lines():
    pf = parse_python("src/pkg/sub/mod.py", SRC)
    by_qn = {s.qualified_name: s for s in pf.symbols}
    assert set(by_qn) == {
        "pkg.sub.mod.top",
        "pkg.sub.mod.App",
        "pkg.sub.mod.App.name",
        "pkg.sub.mod.App._compute",
        "pkg.sub.mod.App._compute.inner",
        "pkg.sub.mod.conditional",
    }
    top = by_qn["pkg.sub.mod.top"]
    assert (top.start_line, top.end_line) == (9, 11)
    assert top.kind == "function"
    assert top.docstring == "Top-level function."
    assert "helpers.clean" in top.calls and "os.path.join" in top.calls

    name = by_qn["pkg.sub.mod.App.name"]
    assert name.kind == "method"
    assert name.start_line == 19  # decorator line included
    assert name.calls == ["self._compute"]

    compute = by_qn["pkg.sub.mod.App._compute"]
    assert "secret" not in compute.calls  # belongs to nested inner()
    assert "u.slug" in compute.calls

    app = by_qn["pkg.sub.mod.App"]
    assert app.bases == ["Base", "t.Generic"]
    assert "def _compute(self): ..." in app.code
    assert (app.start_line, app.end_line) == (14, 26)


def test_imports_resolve_relative():
    pf = parse_python("src/pkg/sub/mod.py", SRC)
    imps = {(i.module, i.name, i.alias) for i in pf.imports}
    assert ("os", None, None) in imps
    assert ("typing", None, "t") in imps
    assert ("pkg.sub", "helpers", None) in imps
    assert ("pkg.core", "Base", None) in imps
    assert ("pkg.core", "util", "u") in imps
    assert ("pkg.sub.sessions", "*", None) in imps


def test_package_relative_import():
    pf = parse_python("src/pkg/__init__.py", b"from .app import App\n")
    assert pf.imports[0].module == "pkg.app"
