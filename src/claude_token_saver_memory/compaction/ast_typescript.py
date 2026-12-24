"""Tree-sitter TypeScript/JavaScript skeletonizer (signatures, types, and JSDoc; bodies stripped).

One grammar package (`tree-sitter-typescript`) covers all of these files: `.ts/.mts/.cts` use the
TypeScript grammar, while `.tsx` and plain JavaScript (`.js/.jsx/.mjs/.cjs`) use the TSX grammar,
which also parses JSX and untyped JavaScript.
"""

from __future__ import annotations

from collections.abc import Callable

from claude_token_saver_memory.compaction.ast_python import (
    MAX_AST_DEPTH,
    outline_with_errors,
    register_skeletonizer,
    skeletonize_generic,
)

_LANGUAGES: dict[str, object] = {}
_FUNCTION_VALUE_TYPES = {"arrow_function", "function_expression", "function", "generator_function"}
_KEEP_TYPE_DECLS = {
    "interface_declaration",
    "type_alias_declaration",
    "enum_declaration",
    "ambient_declaration",
    "function_signature",
}
_FUNCTION_DECLS = {"function_declaration", "generator_function_declaration"}
_CLASS_DECLS = {"class_declaration", "abstract_class_declaration"}
_MODULE_DECLS = {"internal_module", "module"}
_ONE_LINE_MEMBERS = {
    "abstract_method_signature",
    "method_signature",
    "index_signature",
    "property_signature",
}
MAX_TYPE_DECL_LINES = 30
MAX_LINE_CHARS = 160


def _get_language(variant: str) -> object:
    if variant not in _LANGUAGES:
        import tree_sitter_typescript as tsts
        from tree_sitter import Language

        factory = tsts.language_tsx if variant == "tsx" else tsts.language_typescript
        _LANGUAGES[variant] = Language(factory())
    return _LANGUAGES[variant]


class _Formatter:
    def __init__(self, source: bytes) -> None:
        self.src = source

    def text(self, node: object) -> str:
        return self.src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")  # type: ignore[attr-defined]

    def span(self, start: int, end: int) -> str:
        return self.src[start:end].decode("utf-8", errors="replace")

    @staticmethod
    def one_line(text: str, max_chars: int = MAX_LINE_CHARS) -> str:
        single = " ".join(text.split())
        return single if len(single) <= max_chars else single[: max_chars - 4].rstrip() + " ..."

    def reindent(self, node: object, indent: str, max_lines: int = MAX_TYPE_DECL_LINES) -> list[str]:
        """Keep a declaration verbatim, re-indented, capped at max_lines."""
        col = node.start_point[1]  # type: ignore[attr-defined]
        lines = self.text(node).splitlines() or [""]
        out = [f"{indent}{lines[0].strip()}"]
        for ln in lines[1:]:
            lead = len(ln) - len(ln.lstrip())
            out.append(f"{indent}{ln[min(col, lead):].rstrip()}")
        if len(out) > max_lines:
            omitted = len(out) - max_lines
            out = [*out[:max_lines], f"{indent}  // ... ({omitted} lines omitted)"]
        return out

    def header_with_stub(self, node: object, body: object, indent: str) -> list[str]:
        header = self.one_line(self.span(node.start_byte, body.start_byte), 400)  # type: ignore[attr-defined]
        return [f"{indent}{header} {{ ... }}"]

    @staticmethod
    def jsdoc_line(text: str, indent: str) -> str:
        inner = text.strip()[3:]
        if inner.endswith("*/"):
            inner = inner[:-2]
        parts = [ln.strip().lstrip("*").strip() for ln in inner.splitlines()]
        first = next((p for p in parts if p), "")
        if len(first) > 200:
            first = first[:196].rstrip() + " ..."
        more = " ..." if sum(1 for p in parts if p) > 1 else ""
        return f"{indent}/** {first}{more} */"

    # -- statements -------------------------------------------------------------------------

    def block(self, children: list[object], indent: str, depth: int, member: bool = False) -> list[str]:
        out: list[str] = []
        pending_doc: object | None = None
        fmt: Callable[[object, str, int], list[str]] = self.member if member else self.stmt
        for child in children:
            if child.type == "comment":  # type: ignore[attr-defined]
                pending_doc = child if self.text(child).startswith("/**") else None
                continue
            formatted = fmt(child, indent, depth)
            if formatted and pending_doc is not None:
                gap = child.start_point[0] - pending_doc.end_point[0]  # type: ignore[attr-defined]
                if gap <= 1:
                    out.append(self.jsdoc_line(self.text(pending_doc), indent))
            pending_doc = None
            out.extend(formatted)
        return out

    def stmt(self, node: object, indent: str, depth: int) -> list[str]:
        ntype = node.type  # type: ignore[attr-defined]
        if ntype == "import_statement":
            return [f"{indent}{self.one_line(self.text(node), 240)}"]
        if ntype == "export_statement":
            decl = node.child_by_field_name("declaration")  # type: ignore[attr-defined]
            if decl is None:
                return [f"{indent}{self.one_line(self.text(node))}"]
            prefix = self.one_line(self.span(node.start_byte, decl.start_byte))  # type: ignore[attr-defined]
            inner = self.stmt(decl, indent, depth)
            if not inner:
                return [f"{indent}{self.one_line(self.text(node))}"]
            inner[0] = f"{indent}{prefix} {inner[0][len(indent):]}"
            return inner
        if ntype in _FUNCTION_DECLS:
            body = node.child_by_field_name("body")  # type: ignore[attr-defined]
            return self.header_with_stub(node, body, indent) if body else self.reindent(node, indent)
        if ntype in _CLASS_DECLS:
            return self.class_decl(node, indent, depth)
        if ntype in _KEEP_TYPE_DECLS:
            return self.reindent(node, indent)
        if ntype in {"lexical_declaration", "variable_declaration"}:
            return self.variable_decl(node, indent)
        if ntype in _MODULE_DECLS:
            return self.module_decl(node, indent, depth)
        if ntype in {"if_statement", "try_statement"}:
            return self.compound(node, indent, depth)
        if ntype == "expression_statement" and node.named_children:  # type: ignore[attr-defined]
            inner = node.named_children[0]  # type: ignore[attr-defined]
            if inner.type in _MODULE_DECLS:
                return self.module_decl(inner, indent, depth)
            if inner.type == "assignment_expression":
                return [f"{indent}{self.compact_assignment(inner)}"]
        return []

    def compact_assignment(self, node: object, value: object | None = None) -> str:
        text = self.text(node)
        single = " ".join(text.split())
        if "\n" not in text.strip() and len(single) <= 140:
            return single
        value = value or node.child_by_field_name("right") or node.child_by_field_name("value")  # type: ignore[attr-defined]
        if value is None:
            return self.one_line(text)
        lhs = self.one_line(self.span(node.start_byte, value.start_byte), 200)  # type: ignore[attr-defined]
        return f"{lhs} ..."

    def variable_decl(self, node: object, indent: str) -> list[str]:
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]  # type: ignore[attr-defined]
        if len(declarators) == 1:
            value = declarators[0].child_by_field_name("value")
            if value is not None and value.type in _FUNCTION_VALUE_TYPES:
                body = value.child_by_field_name("body")
                if body is not None and body.type == "statement_block":
                    return self.header_with_stub(node, body, indent)
            return [f"{indent}{self.compact_assignment(node, value)}"]
        return [f"{indent}{self.one_line(self.text(node))}"]

    def class_decl(self, node: object, indent: str, depth: int) -> list[str]:
        body = node.child_by_field_name("body")  # type: ignore[attr-defined]
        if body is None:
            return self.reindent(node, indent)
        header = self.one_line(self.span(node.start_byte, body.start_byte), 400)  # type: ignore[attr-defined]
        member_indent = indent + "  "
        if depth >= MAX_AST_DEPTH:
            return [f"{indent}{header} {{", f"{member_indent}...", f"{indent}}}"]
        members = self.block(list(body.named_children), member_indent, depth + 1, member=True)
        return [f"{indent}{header} {{", *(members or [f"{member_indent}..."]), f"{indent}}}"]

    def module_decl(self, node: object, indent: str, depth: int) -> list[str]:
        body = node.child_by_field_name("body")  # type: ignore[attr-defined]
        if body is None:
            return self.reindent(node, indent)
        header = self.one_line(self.span(node.start_byte, body.start_byte), 400)  # type: ignore[attr-defined]
        inner_indent = indent + "  "
        if depth >= MAX_AST_DEPTH:
            return [f"{indent}{header} {{", f"{inner_indent}...", f"{indent}}}"]
        inner = self.block(list(body.named_children), inner_indent, depth + 1)
        return [f"{indent}{header} {{", *(inner or [f"{inner_indent}..."]), f"{indent}}}"]

    def _compound_parts(self, node: object) -> list[tuple[str, object]]:
        """(header, statement_block) pairs for if/else-if/else or try/catch/finally."""
        parts: list[tuple[str, object]] = []
        if node.type == "if_statement":  # type: ignore[attr-defined]
            current: object | None = node
            prefix = ""
            while current is not None and current.type == "if_statement":  # type: ignore[attr-defined]
                cons = current.child_by_field_name("consequence")  # type: ignore[attr-defined]
                if cons is None or cons.type != "statement_block":
                    return []
                head = self.one_line(self.span(current.start_byte, cons.start_byte), 200)  # type: ignore[attr-defined]
                parts.append((f"{prefix}{head}", cons))
                alt = current.child_by_field_name("alternative")  # type: ignore[attr-defined]
                inner = alt.named_children[0] if alt is not None and alt.named_children else None
                if inner is not None and inner.type == "statement_block":
                    parts.append(("else", inner))
                    break
                current, prefix = inner, "else "
            return parts
        body = node.child_by_field_name("body")  # type: ignore[attr-defined]
        if body is None:
            return []
        parts.append(("try", body))
        handler = node.child_by_field_name("handler")  # type: ignore[attr-defined]
        handler_body = handler.child_by_field_name("body") if handler is not None else None
        if handler_body is not None:
            parts.append((self.one_line(self.span(handler.start_byte, handler_body.start_byte), 200), handler_body))
        finalizer = node.child_by_field_name("finalizer")  # type: ignore[attr-defined]
        final_body = finalizer.child_by_field_name("body") if finalizer is not None else None
        if final_body is not None:
            parts.append(("finally", final_body))
        return parts

    def compound(self, node: object, indent: str, depth: int) -> list[str]:
        """Keep if/try blocks that contain declarations (e.g. `if (typeof window !== "undefined")`);
        drop them when they hold nothing worth outlining."""
        if depth >= MAX_AST_DEPTH:
            return []
        inner_indent = indent + "  "
        rendered = [
            (head, self.block(list(block.named_children), inner_indent, depth + 1))  # type: ignore[attr-defined]
            for head, block in self._compound_parts(node)
        ]
        if not any(body for _, body in rendered):
            return []
        out: list[str] = []
        for idx, (head, body) in enumerate(rendered):
            out.append(f"{indent}{'' if idx == 0 else '} '}{head} {{")
            out.extend(body or [f"{inner_indent}..."])
        out.append(f"{indent}}}")
        return out

    # -- class members ------------------------------------------------------------------------

    def member(self, node: object, indent: str, depth: int) -> list[str]:
        ntype = node.type  # type: ignore[attr-defined]
        if ntype == "method_definition":
            body = node.child_by_field_name("body")  # type: ignore[attr-defined]
            return self.header_with_stub(node, body, indent) if body else [f"{indent}{self.one_line(self.text(node))}"]
        if ntype in {"public_field_definition", "field_definition"}:
            value = node.child_by_field_name("value")  # type: ignore[attr-defined]
            if value is not None and value.type in _FUNCTION_VALUE_TYPES:
                body = value.child_by_field_name("body")
                if body is not None and body.type == "statement_block":
                    return self.header_with_stub(node, body, indent)
            return [f"{indent}{self.compact_assignment(node, value)}"]
        if ntype in _ONE_LINE_MEMBERS or ntype == "decorator":
            return [f"{indent}{self.one_line(self.text(node))}"]
        if ntype == "class_static_block":
            return [f"{indent}static {{ ... }}"]
        return []


def _skeletonize(content: str, variant: str) -> str:
    from tree_sitter import Parser

    source = content.replace("\r\n", "\n").encode("utf-8", errors="replace")
    tree = Parser(_get_language(variant)).parse(source)  # type: ignore[arg-type]
    fmt = _Formatter(source)
    out = fmt.block(list(tree.root_node.named_children), "", 0)
    if tree.root_node.has_error:
        return outline_with_errors("\n".join(out), content)
    return "\n".join(out) if out else skeletonize_generic(content)


def skeletonize_typescript(content: str) -> str:
    """Skeletonize .ts/.mts/.cts source with the TypeScript grammar."""
    return _skeletonize(content, "typescript")


def skeletonize_tsx(content: str) -> str:
    """Skeletonize .tsx and JavaScript (.js/.jsx/.mjs/.cjs) source with the TSX grammar."""
    return _skeletonize(content, "tsx")


register_skeletonizer("typescript", [".ts", ".mts", ".cts"], skeletonize_typescript)
register_skeletonizer("tsx", [".tsx"], skeletonize_tsx)
register_skeletonizer("javascript", [".js", ".jsx", ".mjs", ".cjs"], skeletonize_tsx)
