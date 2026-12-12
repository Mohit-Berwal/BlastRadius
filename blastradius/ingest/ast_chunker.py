"""AST chunking for Python via tree-sitter.

Produces one chunk per function / method / class, with exact 1-based line
ranges, plus per-file import records and per-symbol raw call expressions.
The call/import data feeds the Phase 2 dependency graph.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

PY_LANGUAGE = Language(tspython.language())
_parser = Parser(PY_LANGUAGE)

# Class chunks are stored as a skeleton (header, docstring, method signatures)
# rather than the full body, so large classes don't produce huge chunks that
# duplicate their methods. The line range still covers the whole class.
MAX_CLASS_SKELETON_LINES = 120
MAX_CLASS_DOC_LINES = 20  # keep long docstrings from crowding out method signatures


@dataclass
class ImportRecord:
    module: str            # absolute dotted module, relative imports resolved
    name: str | None       # imported name for `from x import name`, None for `import x`
    alias: str | None
    line: int


@dataclass
class Symbol:
    kind: str              # function | method | class
    name: str
    qualified_name: str
    parent_qualified_name: str | None
    start_line: int
    end_line: int
    signature: str
    docstring: str | None
    code: str
    calls: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.code.encode("utf-8")).hexdigest()[:16]


@dataclass
class ParsedFile:
    path: str
    module: str
    imports: list[ImportRecord]
    symbols: list[Symbol]


def module_name_for(path: str) -> str:
    """Map a repo-relative path to a dotted module: src/flask/app.py -> flask.app."""
    p = PurePosixPath(path)
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _text(node: Node | None, src: bytes) -> str:
    if node is None:
        return ""
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _docstring(body: Node | None, src: bytes) -> str | None:
    if body is None or body.named_child_count == 0:
        return None
    first = body.named_children[0]
    if first.type == "expression_statement" and first.named_child_count:
        expr = first.named_children[0]
        if expr.type == "string":
            raw = _text(expr, src)
            for q in ('"""', "'''", '"', "'"):
                stripped = raw.lstrip("rRbBuUfF")
                if stripped.startswith(q) and stripped.endswith(q) and len(stripped) >= 2 * len(q):
                    return stripped[len(q) : -len(q)].strip()
            return raw
    return None


def _resolve_relative(current_module: str, is_package: bool, dots: int, rel: str) -> str:
    pkg_parts = current_module.split(".") if current_module else []
    if not is_package:
        pkg_parts = pkg_parts[:-1]
    up = dots - 1
    if up:
        pkg_parts = pkg_parts[:-up] if up <= len(pkg_parts) else []
    base = ".".join(pkg_parts)
    if rel:
        return f"{base}.{rel}" if base else rel
    return base


def _parse_imports(root: Node, src: bytes, module: str, is_package: bool) -> list[ImportRecord]:
    out: list[ImportRecord] = []

    def visit(node: Node) -> None:
        if node.type == "import_statement":
            for child in node.named_children:
                line = node.start_point[0] + 1
                if child.type == "dotted_name":
                    out.append(ImportRecord(_text(child, src), None, None, line))
                elif child.type == "aliased_import":
                    out.append(ImportRecord(
                        _text(child.child_by_field_name("name"), src), None,
                        _text(child.child_by_field_name("alias"), src), line))
            return
        if node.type == "import_from_statement":
            line = node.start_point[0] + 1
            mod_node = node.child_by_field_name("module_name")
            mod_text = _text(mod_node, src)
            if mod_node is not None and mod_node.type == "relative_import":
                dots = len(mod_text) - len(mod_text.lstrip("."))
                resolved = _resolve_relative(module, is_package, dots, mod_text[dots:])
            else:
                resolved = mod_text
            names = [c for c in node.children_by_field_name("name")]
            if not names and any(c.type == "wildcard_import" for c in node.children):
                out.append(ImportRecord(resolved, "*", None, line))
            for n in names:
                if n.type == "aliased_import":
                    out.append(ImportRecord(resolved, _text(n.child_by_field_name("name"), src),
                                            _text(n.child_by_field_name("alias"), src), line))
                else:
                    out.append(ImportRecord(resolved, _text(n, src), None, line))
            return
        # Imports can live inside functions / if TYPE_CHECKING blocks; recurse,
        # but not into nested defs (those are function-local, still useful though).
        for c in node.named_children:
            visit(c)

    visit(root)
    return out


def _collect_calls(body: Node, src: bytes) -> list[str]:
    """Callee expressions within body, not descending into nested defs/classes."""
    calls: list[str] = []
    seen: set[str] = set()
    stack = [body]
    while stack:
        node = stack.pop()
        if node.type in ("function_definition", "class_definition") and node is not body:
            continue
        if node.type == "call":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type in ("identifier", "attribute"):
                t = _text(fn, src)
                if t not in seen and len(t) < 200:
                    seen.add(t)
                    calls.append(t)
        stack.extend(reversed(node.named_children))
    return calls


def _header_colon(def_node: Node) -> Node | None:
    """The ':' token that ends a def/class header (comments after it belong to the body)."""
    colon = None
    for c in def_node.children:
        if c.type == ":":
            colon = c
        elif c.type == "block":
            break
    return colon


def _signature(def_node: Node, src: bytes) -> str:
    colon = _header_colon(def_node)
    end = colon.end_byte if colon is not None else def_node.end_byte
    sig = src[def_node.start_byte : end].decode("utf-8", errors="replace").rstrip()
    return " ".join(sig.split())


def _class_skeleton(outer: Node, cls: Node, src: bytes, lines: list[str]) -> str:
    body = cls.child_by_field_name("body")
    colon = _header_colon(cls)
    header_end = colon.end_point[0] if colon is not None else cls.start_point[0]
    out = lines[outer.start_point[0] : header_end + 1]
    if body is not None and body.named_child_count:
        first = body.named_children[0]
        if first.type == "expression_statement" and first.named_children and first.named_children[0].type == "string":
            doc = lines[header_end + 1 : first.end_point[0] + 1]
            if len(doc) > MAX_CLASS_DOC_LINES:
                indent = doc[0][: len(doc[0]) - len(doc[0].lstrip())]
                doc = doc[:MAX_CLASS_DOC_LINES] + [f'{indent}... (docstring truncated) """']
            out = out + doc
        for child in body.named_children:
            target = child
            if child.type == "decorated_definition":
                target = child.child_by_field_name("definition") or child
            if target.type == "function_definition":
                out.append("    " + _signature(target, src) + " ...")
            elif target.type == "expression_statement" and child.start_point[0] > header_end:
                stmt = lines[child.start_point[0]].strip()
                if "=" in stmt and len(stmt) < 120:
                    out.append("    " + stmt)
    if len(out) > MAX_CLASS_SKELETON_LINES:
        out = out[:MAX_CLASS_SKELETON_LINES] + ["    # ... truncated"]
    return "\n".join(out)


def parse_python(path: str, source: bytes) -> ParsedFile:
    module = module_name_for(path)
    is_package = PurePosixPath(path).name == "__init__.py"
    tree = _parser.parse(source)
    root = tree.root_node
    lines = source.decode("utf-8", errors="replace").splitlines()
    symbols: list[Symbol] = []

    def walk(container: Node, parent_qn: str, parent_kind: str | None) -> None:
        for child in container.named_children:
            outer = child
            node = child
            if child.type == "decorated_definition":
                node = child.child_by_field_name("definition")
                if node is None:
                    continue
            if node.type not in ("function_definition", "class_definition"):
                # Defs nested in if/try blocks at module or class level still count.
                if node.type in ("if_statement", "try_statement", "with_statement", "block",
                                 "else_clause", "except_clause", "finally_clause", "elif_clause"):
                    walk(node, parent_qn, parent_kind)
                continue

            name = _text(node.child_by_field_name("name"), src=source)
            qn = f"{parent_qn}.{name}" if parent_qn else name
            body = node.child_by_field_name("body")
            start, end = outer.start_point[0] + 1, outer.end_point[0] + 1

            if node.type == "class_definition":
                supers = node.child_by_field_name("superclasses")
                bases = [
                    _text(a, source) for a in (supers.named_children if supers else [])
                    if a.type in ("identifier", "attribute")
                ]
                symbols.append(Symbol(
                    kind="class", name=name, qualified_name=qn,
                    parent_qualified_name=parent_qn or None,
                    start_line=start, end_line=end,
                    signature=_signature(node, source),
                    docstring=_docstring(body, source),
                    code=_class_skeleton(outer, node, source, lines),
                    bases=bases,
                ))
                if body is not None:
                    walk(body, qn, "class")
            else:
                kind = "method" if parent_kind == "class" else "function"
                symbols.append(Symbol(
                    kind=kind, name=name, qualified_name=qn,
                    parent_qualified_name=parent_qn or None,
                    start_line=start, end_line=end,
                    signature=_signature(node, source),
                    docstring=_docstring(body, source),
                    code="\n".join(lines[start - 1 : end]),
                    calls=_collect_calls(body, source) if body is not None else [],
                ))
                if body is not None:
                    walk(body, qn, "function")

    walk(root, module, None)
    imports = _parse_imports(root, source, module, is_package)
    return ParsedFile(path=path, module=module, imports=imports, symbols=symbols)
