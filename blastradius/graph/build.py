"""Phase 2: build the symbol dependency graph and file co-change table.

Static resolution of Python call expressions against the repo's own symbols:

  foo()               nested defs, then module-level names and imports
  mod.func() / A.b()  through import bindings, re-exports and star imports
  self.m() / cls.m()  the enclosing class's MRO
  super().m()         the MRO after the enclosing class
  self.attr.m()       attr's type, from `self.attr = X(...)` in the class's methods
                      or a class-level `attr: X` / `attr = X`
  g.m()               g's type, for a module-level `g: X = ...` (e.g. Flask's proxies)
  x.m()               x's type, from `x = X(...)`, `with X() as x`, annotations,
                      the return type of a factory, or a pytest fixture of that name
  obj.m() otherwise   any method named m, if at most two exist (low confidence)

Calls that resolve to code outside the repo (stdlib, third-party) are dropped.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

import psycopg

MAX_DEPTH = 6
CONF_EXACT = 1.0
CONF_ATTR = 0.8       # through self.attr's inferred type
CONF_VAR = 0.8        # through a local variable's inferred type
CONF_OVERRIDE = 0.6   # an override depends on the base method's contract
CONF_FALLBACK = 0.3   # unique method name, receiver type unknown

# Method names that builtin containers/strings also have: a call like
# `x.append()` on an unknown receiver is far more likely to be a list.
_BUILTIN_METHODS = {
    n for t in (list, dict, str, bytes, set, tuple, int, float, bytearray, frozenset, object)
    for n in dir(t)
}
_ANN_SKIP = {
    "Optional", "Union", "None", "Any", "List", "Dict", "Type", "type", "Callable",
    "Iterator", "Iterable", "Generator", "AsyncIterator", "Awaitable", "Sequence",
    "Mapping", "ClassVar", "Self", "str", "int", "bool", "bytes", "float", "list",
    "dict", "tuple", "set", "object",
}


@dataclass
class Sym:
    id: int
    qn: str
    kind: str
    name: str
    parent: str | None
    module: str
    path: str
    calls: list[str]
    bases: list[str]
    meta: dict


@dataclass
class Resolver:
    syms: list[Sym]
    files: list[dict]
    by_qn: dict[str, list[Sym]] = field(default_factory=lambda: defaultdict(list))
    modules: set[str] = field(default_factory=set)
    bind: dict[str, dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    star: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    methods_by_name: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    fixtures: dict[str, list[Sym]] = field(default_factory=lambda: defaultdict(list))
    self_attrs: dict[str, dict[str, tuple[str, str]]] = field(default_factory=lambda: defaultdict(dict))
    globals: dict[str, dict[str, dict]] = field(default_factory=dict)
    _mro: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for f in self.files:
            mod = f["module"]
            self.modules.add(mod)
            self.globals[mod] = f.get("globals") or {}
            for imp in f["imports"]:
                m, n, a = imp["module"], imp.get("name"), imp.get("alias")
                if n is None:
                    if a:
                        self.bind[mod][a] = m
                    else:
                        head = m.split(".")[0]
                        self.bind[mod].setdefault(head, head)
                elif n == "*":
                    self.star[mod].append(m)
                else:
                    self.bind[mod][a or n] = f"{m}.{n}" if m else n
        for s in self.syms:
            self.by_qn[s.qn].append(s)
        for s in self.syms:
            if s.parent == s.module:  # module-level definition shadows imports
                self.bind[s.module][s.name] = s.qn
            if s.kind == "method":
                self.methods_by_name[s.name].append(s.qn)
                for key, expr in s.meta.get("locals", {}).items():
                    if key.startswith("self.") and key.count(".") == 1:
                        self.self_attrs[s.parent].setdefault(key[5:], (s.qn, expr))
            if any("fixture" in d for d in s.meta.get("decorators", [])):
                self.fixtures[s.name].append(s)

    # ------------------------------------------------------------ lookups

    def kind(self, qn: str) -> str | None:
        syms = self.by_qn.get(qn)
        return syms[0].kind if syms else None

    def sym(self, qn: str) -> Sym:
        return self.by_qn[qn][0]

    def binding(self, module: str, name: str, depth: int = 0) -> str | None:
        b = self.bind.get(module, {}).get(name)
        if b:
            return b
        if depth < 3:
            for sm in self.star.get(module, []):
                b = self.binding(sm, name, depth + 1)
                if b:
                    return b
        return None

    def resolve_dotted(self, dotted: str, depth: int = 0) -> str | None:
        """A dotted path to a repo symbol qn or module name, following re-exports."""
        if depth > MAX_DEPTH:
            return None
        if dotted in self.by_qn or dotted in self.modules:
            return dotted
        parts = dotted.split(".")
        for i in range(len(parts) - 1, 0, -1):
            prefix, rest = ".".join(parts[:i]), parts[i:]
            if prefix in self.modules:
                b = self.binding(prefix, rest[0])
                if b and b != dotted:
                    return self.resolve_dotted(".".join([b, *rest[1:]]), depth + 1)
                return None
            if self.kind(prefix) == "class":
                member = self.lookup_member(prefix, rest[0])
                return member if member and len(rest) == 1 else None
        return None

    def resolve_name(self, scope: str, name: str) -> str | None:
        """A bare name as seen from inside symbol `scope` (or from module `scope`)."""
        if scope not in self.by_qn:
            b = self.binding(scope, name)
            return self.resolve_dotted(b) if b else None
        s = self.sym(scope)
        q: str | None = scope
        while q and q != s.module:  # nested defs in enclosing functions
            if self.kind(q) in ("function", "method") and f"{q}.{name}" in self.by_qn:
                return f"{q}.{name}"
            q = self.sym(q).parent if q in self.by_qn else None
        b = self.binding(s.module, name)
        return self.resolve_dotted(b) if b else None

    def enclosing_class(self, scope: str) -> str | None:
        if scope not in self.by_qn:
            return None
        q = self.sym(scope).parent
        while q and q in self.by_qn:
            if self.kind(q) == "class":
                return q
            q = self.sym(q).parent
        return None

    def mro(self, cls: str) -> list[str]:
        if cls in self._mro:
            return self._mro[cls]
        self._mro[cls] = [cls]  # guards against cycles while computing
        out = [cls]
        for base in self.sym(cls).bases:
            b = self.resolve_ref(cls, base)
            if b and self.kind(b) == "class":
                out += [c for c in self.mro(b) if c not in out]
        self._mro[cls] = out
        return out

    def lookup_member(self, cls: str, name: str, skip_self: bool = False) -> str | None:
        for c in self.mro(cls)[1 if skip_self else 0:]:
            if f"{c}.{name}" in self.by_qn:
                return f"{c}.{name}"
        return None

    def resolve_ref(self, scope: str, ref: str) -> str | None:
        """A dotted reference (base class, annotation, callee) seen from `scope`."""
        head, _, rest = ref.partition(".")
        target = self.resolve_name(scope, head)
        if target is None:
            return None
        return self.resolve_dotted(f"{target}.{rest}") if rest else target

    # ------------------------------------------------------------ types

    def _scope_chain(self, scope: str):
        q: str | None = scope if scope in self.by_qn else None
        while q and q in self.by_qn and self.kind(q) in ("function", "method"):
            yield self.sym(q)
            q = self.sym(q).parent

    def is_var(self, scope: str, name: str) -> bool:
        return any(name in s.meta.get("locals", {}) or name in s.meta.get("params", {})
                   for s in self._scope_chain(scope))

    def type_of_var(self, scope: str, var: str, depth: int) -> str | None:
        for s in self._scope_chain(scope):
            if var in s.meta.get("locals", {}):
                return self.type_of_expr(s.qn, s.meta["locals"][var], depth + 1)
            if var in s.meta.get("params", {}):
                ann = s.meta["params"][var]
                if ann:
                    return self.type_of_annotation(s.qn, ann)
                fx = self.fixture_for(s, var)
                return self.return_type(fx.qn, depth + 1) if fx else None
        return None

    def fixture_for(self, user: Sym, name: str) -> Sym | None:
        cands = self.fixtures.get(name)
        if not cands or user.name == name and user in cands:
            return None
        for c in cands:
            if c.module == user.module:
                return c
        best = None
        for c in cands:  # the nearest conftest.py above the user's module
            pkg = c.module.rsplit(".", 1)[0] if c.module.endswith("conftest") else c.module
            if (user.module + ".").startswith(pkg + ".") and (best is None or len(pkg) > len(best[0])):
                best = (pkg, c)
        return best[1] if best else None

    def type_of_annotation(self, scope: str, ann: str) -> str | None:
        for tok in re.findall(r"[A-Za-z_][\w.]*", ann):
            if tok.split(".")[-1] in _ANN_SKIP:
                continue
            t = self.resolve_ref(scope, tok)
            if t and self.kind(t) == "class":
                return t
        return None

    def type_of_expr(self, scope: str, expr: str, depth: int) -> str | None:
        if depth > MAX_DEPTH:
            return None
        if expr.endswith("()"):
            hit = self.resolve_callee(scope, expr[:-2], depth + 1)
            if not hit:
                return None
            target = hit[0]
            if self.kind(target) == "class":
                return target
            return self.return_type(target, depth + 1)
        if "." not in expr:
            return self.type_of_var(scope, expr, depth + 1)
        head, _, attr = expr.partition(".")
        cls = self.enclosing_class(scope)
        if head == "self" and cls and "." not in attr:
            return self.attr_type(cls, attr, depth + 1)
        t = self.resolve_ref(scope, expr)
        return t if t and self.kind(t) == "class" else None

    def return_type(self, fn: str, depth: int) -> str | None:
        if depth > MAX_DEPTH or fn not in self.by_qn:
            return None
        meta = self.sym(fn).meta
        if meta.get("return_ann"):
            t = self.type_of_annotation(fn, meta["return_ann"])
            if t:
                return t
        for r in meta.get("returns", []):
            t = self.type_of_expr(fn, r, depth + 1)
            if t:
                return t
        return None

    def class_attr(self, cls: str, attr: str) -> tuple[str, dict] | None:
        for c in self.mro(cls):
            fact = self.sym(c).meta.get("attrs", {}).get(attr)
            if fact:
                return c, fact
        return None

    def type_of_fact(self, scope: str, fact: dict, depth: int) -> str | None:
        """Type of a variable from its {"ann", "value"} fact."""
        if fact.get("ann"):
            t = self.type_of_annotation(scope, fact["ann"])
            if t:
                return t
        value = fact.get("value")
        if not value:
            return None
        if value.endswith("()"):
            return self.type_of_expr(scope, value, depth + 1)
        t = self.resolve_ref(scope, value)  # `attr = SomeClass`
        return t if t and self.kind(t) == "class" else None

    def attr_type(self, cls: str, attr: str, depth: int) -> str | None:
        for c in self.mro(cls):
            hit = self.self_attrs.get(c, {}).get(attr)
            if hit:
                return self.type_of_expr(hit[0], hit[1], depth + 1)
        hit = self.class_attr(cls, attr)
        return self.type_of_fact(hit[0], hit[1], depth + 1) if hit else None

    def global_type(self, dotted: str, depth: int = 0) -> str | None:
        """Type of a module-level variable, following re-exports: flask.request -> Request."""
        if depth > MAX_DEPTH:
            return None
        parts = dotted.split(".")
        for i in range(len(parts) - 1, 0, -1):
            prefix = ".".join(parts[:i])
            if prefix not in self.modules:
                continue
            name, rest = parts[i], parts[i + 1:]
            if not rest and name in self.globals.get(prefix, {}):
                return self.type_of_fact(prefix, self.globals[prefix][name], depth + 1)
            b = self.binding(prefix, name)
            if b and b != ".".join(parts[: i + 1]):
                return self.global_type(".".join([b, *rest]), depth + 1)
            return None
        return None

    # ------------------------------------------------------------ calls

    def resolve_callee(self, scope: str, callee: str, depth: int = 0) -> tuple[str, float] | None:
        if depth > MAX_DEPTH:
            return None
        parts = callee.split(".")
        cls = self.enclosing_class(scope)
        if parts[0] == "super()" and len(parts) == 2:
            m = self.lookup_member(cls, parts[1], skip_self=True) if cls else None
            return (m, CONF_EXACT) if m else None
        if parts[0] in ("self", "cls") and cls:
            if len(parts) == 1:  # cls(...) in a classmethod
                return (cls, CONF_EXACT) if parts[0] == "cls" else None
            if len(parts) == 2:
                m = self.lookup_member(cls, parts[1])
                if m:
                    return (m, CONF_EXACT)
                hit = self.class_attr(cls, parts[1])  # self.response_class(...)
                if hit and hit[1].get("value") and not hit[1]["value"].endswith("()"):
                    t = self.resolve_ref(hit[0], hit[1]["value"])
                    if t and self.kind(t) in ("class", "function"):
                        return (t, CONF_ATTR)
                return None
            if len(parts) == 3:
                t = self.attr_type(cls, parts[1], depth + 1)
                m = self.lookup_member(t, parts[2]) if t else None
                return (m, CONF_ATTR) if m else None
            return None
        head = parts[0]
        if self.is_var(scope, head) and head not in ("self", "cls"):
            if len(parts) == 1:
                return None
            t = self.type_of_var(scope, head, depth + 1)
            if t and len(parts) == 2:
                m = self.lookup_member(t, parts[1])
                return (m, CONF_VAR) if m else None
            return None
        t = self.resolve_ref(scope, callee)
        if t and t in self.by_qn:
            return (t, CONF_EXACT)
        if len(parts) >= 2:  # method on a module-level variable: current_app.ensure_sync()
            module = self.sym(scope).module if scope in self.by_qn else scope
            b = self.binding(module, head)
            obj = ".".join([b or f"{module}.{head}", *parts[1:-1]])
            gt = self.global_type(obj)
            m = self.lookup_member(gt, parts[-1]) if gt else None
            if m:
                return (m, CONF_VAR)
        return None

    def fallback(self, scope: str, callee: str) -> list[tuple[str, float]]:
        """Method-name match for `obj.m()` whose receiver is not a known module/import."""
        parts = callee.split(".")
        if len(parts) < 2 or parts[-1] in _BUILTIN_METHODS or parts[-1].startswith("__"):
            return []
        s = self.sym(scope)
        if not self.is_var(scope, parts[0]) and self.binding(s.module, parts[0]):
            return []  # receiver is an import (likely external): don't guess
        cands = self.methods_by_name.get(parts[-1], [])
        if 1 <= len(cands) <= 2:
            return [(c, CONF_FALLBACK / len(cands)) for c in cands]
        return []


def load(conn: psycopg.Connection, repo_id: int) -> Resolver:
    files = conn.execute(
        "SELECT path, module, imports, globals FROM files WHERE repo_id = %s", (repo_id,)
    ).fetchall()
    rows = conn.execute(
        """SELECT s.id, s.qualified_name, s.kind, s.name, s.parent_qualified_name,
                  f.module, f.path, s.calls, s.bases, s.meta
           FROM symbols s JOIN files f ON f.id = s.file_id
           WHERE s.repo_id = %s ORDER BY s.id""",
        (repo_id,),
    ).fetchall()
    syms = [Sym(r["id"], r["qualified_name"], r["kind"], r["name"], r["parent_qualified_name"],
                r["module"], r["path"], r["calls"], r["bases"], r["meta"]) for r in rows]
    return Resolver(syms, files)


def compute_edges(res: Resolver) -> tuple[dict[tuple[int, int, str], float], dict[str, int]]:
    edges: dict[tuple[int, int, str], float] = {}
    stats = defaultdict(int)

    def add(src: Sym, dst_qn: str, kind: str, conf: float) -> None:
        for d in res.by_qn.get(dst_qn, []):
            if d.id != src.id:
                key = (src.id, d.id, kind)
                edges[key] = max(edges.get(key, 0.0), conf)

    for s in res.syms:
        if s.kind == "class":
            for base in s.bases:
                b = res.resolve_ref(s.qn, base)
                if b and res.kind(b) == "class":
                    add(s, b, "inherits", CONF_EXACT)
            continue
        if s.kind == "method":
            base_m = res.lookup_member(s.parent, s.name, skip_self=True)
            if base_m:
                add(s, base_m, "overrides", CONF_OVERRIDE)
        for p in s.meta.get("params", {}):
            fx = res.fixture_for(s, p)
            if fx:
                add(s, fx.qn, "fixture", CONF_EXACT)
                stats["fixture_uses"] += 1
        for callee in s.calls:
            stats["call_exprs"] += 1
            hit = res.resolve_callee(s.qn, callee)
            if hit:
                stats["resolved_exact" if hit[1] == CONF_EXACT else "resolved_inferred"] += 1
                add(s, hit[0], "calls", hit[1])
                if res.kind(hit[0]) == "class":  # instantiation also runs __init__
                    init = res.lookup_member(hit[0], "__init__")
                    if init:
                        add(s, init, "calls", hit[1])
                continue
            fb = res.fallback(s.qn, callee)
            if fb:
                stats["resolved_fallback"] += 1
                for qn, conf in fb:
                    add(s, qn, "calls", conf)
            else:
                stats["unresolved"] += 1
    return edges, dict(stats)


def build_graph(conn: psycopg.Connection, repo_id: int) -> dict[str, int]:
    res = load(conn, repo_id)
    edges, stats = compute_edges(res)
    with conn.transaction():
        conn.execute("DELETE FROM edges WHERE repo_id = %s", (repo_id,))
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO edges (repo_id, src_id, dst_id, kind, confidence) VALUES (%s,%s,%s,%s,%s)",
                [(repo_id, a, b, k, c) for (a, b, k), c in edges.items()],
            )
        conn.execute("DELETE FROM file_cochange WHERE repo_id = %s", (repo_id,))
        conn.execute(
            """WITH cf AS (
                   SELECT cf.sha, cf.path FROM commit_files cf
                   JOIN files f ON f.repo_id = cf.repo_id AND f.path = cf.path
                   WHERE cf.repo_id = %(r)s),
               small AS (SELECT sha FROM cf GROUP BY sha HAVING count(*) BETWEEN 2 AND 30)
               INSERT INTO file_cochange (repo_id, path_a, path_b, n_commits)
               SELECT %(r)s, a.path, b.path, count(*)
               FROM cf a JOIN cf b ON a.sha = b.sha AND a.path <> b.path
               WHERE a.sha IN (SELECT sha FROM small)
               GROUP BY a.path, b.path""",
            {"r": repo_id},
        )
    by_kind = defaultdict(int)
    for (_, _, k) in edges:
        by_kind[k] += 1
    return {"symbols": len(res.syms), **stats, **{f"edges_{k}": v for k, v in sorted(by_kind.items())}}
