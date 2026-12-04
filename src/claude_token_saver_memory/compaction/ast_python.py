"""Tree-sitter Python AST skeletonizer with a pluggable language registry."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

SkeletonizerFn = Callable[[str], str]

_LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
}

_SKELETONIZERS: dict[str, SkeletonizerFn] = {}
_PYTHON_LANGUAGE: object | None = None


def _get_python_language() -> object:
    global _PYTHON_LANGUAGE
    if _PYTHON_LANGUAGE is None:
        import tree_sitter_python as tspython
        from tree_sitter import Language

        _PYTHON_LANGUAGE = Language(tspython.language())
    return _PYTHON_LANGUAGE

_GENERIC_DECL_RE = re.compile(
    r"^\s*(?:"
    r"import\b|from\b|export\b|package\b|using\b|include\b|#include\b|"
    r"(?:pub\s+)?(?:async\s+)?(?:def|class|interface|type|struct|enum|trait|func|function|fn|impl)\b|"
    r"(?:public|private|protected|internal)\s+(?:static\s+)?(?:async\s+)?[\w<>\[\],\s]+\s+\w+\s*\("
    r")"
)


def register_skeletonizer(language: str, extensions: list[str], fn: SkeletonizerFn) -> None:
    """Register a Tree-sitter skeletonizer for a language and its file extensions."""
    lang = language.lower()
    _SKELETONIZERS[lang] = fn
    for ext in extensions:
        _LANGUAGE_BY_EXT[ext.lower()] = lang


def detect_code_language(file_path: str | None = None, content: str = "") -> str:
    if file_path:
        ext = Path(file_path).suffix.lower()
        if ext in _LANGUAGE_BY_EXT:
            return _LANGUAGE_BY_EXT[ext]
        if ext:
            return ext.lstrip(".")
    # Lightweight heuristic when file_path isn't supplied.
    if (
        re.search(r"^\s*(?:async\s+)?def\s+\w+\s*\(", content, re.MULTILINE)
        or re.search(
            r"^\s*class\s+[A-Za-z_]\w*(?:\s*\([^)]*\))?\s*:(?:\s*#.*)?$",
            content,
            re.MULTILINE,
        )
        or re.search(r"^\s*from\s+[A-Za-z_.][\w.]*\s+import\s+", content, re.MULTILINE)
    ):
        return "python"
    return "generic"


def _node_text(source_bytes: bytes, node: object) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")  # type: ignore[attr-defined]


def _extract_docstring_node(block_node: object) -> object | None:
    """Return the first statement in a Python block if it is a string literal docstring."""
    named = getattr(block_node, "named_children", [])
    for child in named:
        if child.type == "comment":
            continue
        if child.type == "expression_statement" and child.named_children:
            first_expr = child.named_children[0]
            if first_expr.type in {"string", "concatenated_string"}:
                return child
        break
    return None


_DOC_QUOTE_RE = re.compile(r"^([rRuUfFbB]{0,2})(\"\"\"|'''|\"|')")


def _truncate_docstring(doc_text: str, max_chars: int) -> str:
    """Truncate a long Python docstring while keeping matching valid quote delimiters."""
    stripped = doc_text.strip()
    if len(stripped) <= max_chars:
        return stripped

    m = _DOC_QUOTE_RE.match(stripped)
    if not m:
        return stripped.splitlines()[0][:max_chars].rstrip()

    prefix, quote = m.group(1), m.group(2)
    inner = stripped[len(prefix) + len(quote) :]
    if inner.endswith(quote):
        inner = inner[: -len(quote)]

    lines = [ln.strip() for ln in inner.splitlines() if ln.strip()]
    first_line = lines[0] if lines else ""
    if len(quote) == 1 and quote in first_line:
        first_line = first_line.split(quote, 1)[0]

    budget = max(12, max_chars - len(prefix) - (2 * len(quote)) - 4)
    if len(first_line) > budget:
        first_line = first_line[:budget].rstrip()
    first_line = first_line.rstrip(quote[0]).rstrip("\\")
    return f"{prefix}{quote}{first_line} ...{quote}"


def _indent_block(text: str, indent: str) -> str:
    lines = text.splitlines()
    return "\n".join(f"{indent}{line}" if line.strip() else "" for line in lines)


def _compact_assignment(text: str, max_chars: int = 140) -> str:
    single = text.strip()
    if len(single) <= max_chars and "\n" not in single:
        return single
    first_line = single.splitlines()[0]
    if "=" in first_line:
        lhs = first_line.split("=", 1)[0].rstrip()
        return f"{lhs} = ..."
    if len(first_line) > max_chars:
        return first_line[: max_chars - 3].rstrip() + "..."
    return f"{first_line} ..."


def _format_function(
    source_bytes: bytes,
    fn_node: object,
    indent: str,
    decorators: list[str] | None = None,
) -> list[str]:
    out: list[str] = []
    for dec in decorators or []:
        out.append(f"{indent}{dec.strip()}")

    body_node = fn_node.child_by_field_name("body")  # type: ignore[attr-defined]
    if body_node is None:
        out.append(_indent_block(_node_text(source_bytes, fn_node).strip(), indent))
        return out

    # Slice from function start through the colon immediately preceding body.
    header_bytes = source_bytes[fn_node.start_byte : body_node.start_byte]  # type: ignore[attr-defined]
    header = header_bytes.decode("utf-8", errors="replace").rstrip()
    # Normalize indentation on multi-line signatures.
    header_lines = header.splitlines()
    if len(header_lines) == 1:
        out.append(f"{indent}{header_lines[0].lstrip()}")
    else:
        base_leading = len(header_lines[0]) - len(header_lines[0].lstrip())
        for idx, line in enumerate(header_lines):
            if idx == 0:
                out.append(f"{indent}{line.lstrip()}")
            else:
                stripped = line[base_leading:] if len(line) >= base_leading else line.lstrip()
                out.append(f"{indent}{stripped}")

    body_indent = indent + "    "
    doc_node = _extract_docstring_node(body_node)
    if doc_node is not None:
        doc_text = _truncate_docstring(_node_text(source_bytes, doc_node), 220)
        out.append(f"{body_indent}{doc_text}")
    out.append(f"{body_indent}...")
    return out


def _format_class(
    source_bytes: bytes,
    cls_node: object,
    indent: str,
    decorators: list[str] | None = None,
) -> list[str]:
    out: list[str] = []
    for dec in decorators or []:
        out.append(f"{indent}{dec.strip()}")

    body_node = cls_node.child_by_field_name("body")  # type: ignore[attr-defined]
    if body_node is None:
        out.append(f"{indent}{_node_text(source_bytes, cls_node).strip()}")
        return out

    header_bytes = source_bytes[cls_node.start_byte : body_node.start_byte]  # type: ignore[attr-defined]
    header = header_bytes.decode("utf-8", errors="replace").strip()
    out.append(f"{indent}{header}")

    member_indent = indent + "    "
    doc_node = _extract_docstring_node(body_node)
    added_members = 0

    for child in body_node.named_children:  # type: ignore[attr-defined]
        if doc_node is not None and child.start_byte == doc_node.start_byte:
            doc_text = _truncate_docstring(_node_text(source_bytes, child), 220)
            out.append(f"{member_indent}{doc_text}")
            added_members += 1
            continue

        ctype = child.type
        if ctype == "decorated_definition":
            decs = [
                _node_text(source_bytes, c)
                for c in child.named_children
                if c.type == "decorator"
            ]
            defn = child.child_by_field_name("definition")
            if defn is not None:
                if defn.type == "function_definition":
                    out.extend(_format_function(source_bytes, defn, member_indent, decs))
                    added_members += 1
                elif defn.type == "class_definition":
                    out.extend(_format_class(source_bytes, defn, member_indent, decs))
                    added_members += 1
        elif ctype == "function_definition":
            out.extend(_format_function(source_bytes, child, member_indent))
            added_members += 1
        elif ctype == "class_definition":
            out.extend(_format_class(source_bytes, child, member_indent))
            added_members += 1
        elif ctype == "expression_statement" and child.named_children:
            inner = child.named_children[0]
            if inner.type in {"assignment", "type_alias_statement"}:
                out.append(f"{member_indent}{_compact_assignment(_node_text(source_bytes, inner))}")
                added_members += 1
        elif ctype == "type_alias_statement":
            out.append(f"{member_indent}{_compact_assignment(_node_text(source_bytes, child))}")
            added_members += 1

    if added_members == 0:
        out.append(f"{member_indent}...")
    return out


def skeletonize_python(content: str) -> str:
    """Strip Python implementation bodies using tree-sitter-python, keeping interfaces & docstrings."""
    from tree_sitter import Parser

    source_bytes = content.replace("\r\n", "\n").encode("utf-8")
    parser = Parser(_get_python_language())  # type: ignore[arg-type]
    tree = parser.parse(source_bytes)
    root = tree.root_node

    out: list[str] = []
    module_doc = _extract_docstring_node(root)

    for child in root.named_children:
        if module_doc is not None and child.start_byte == module_doc.start_byte:
            out.append(_truncate_docstring(_node_text(source_bytes, child), 260))
            continue

        ctype = child.type
        if ctype in {"import_statement", "import_from_statement", "future_import_statement"}:
            out.append(_node_text(source_bytes, child).strip())
        elif ctype == "decorated_definition":
            decs = [
                _node_text(source_bytes, c)
                for c in child.named_children
                if c.type == "decorator"
            ]
            defn = child.child_by_field_name("definition")
            if defn is not None:
                if defn.type == "function_definition":
                    out.extend(_format_function(source_bytes, defn, "", decs))
                elif defn.type == "class_definition":
                    out.extend(_format_class(source_bytes, defn, "", decs))
        elif ctype == "function_definition":
            out.extend(_format_function(source_bytes, child, ""))
        elif ctype == "class_definition":
            out.extend(_format_class(source_bytes, child, ""))
        elif ctype == "type_alias_statement":
            out.append(_compact_assignment(_node_text(source_bytes, child)))
        elif ctype == "expression_statement" and child.named_children:
            inner = child.named_children[0]
            if inner.type == "assignment":
                out.append(_compact_assignment(_node_text(source_bytes, inner)))

    if not out:
        return skeletonize_generic(content)
    return "\n".join(out)


def skeletonize_generic(content: str) -> str:
    """Structural outline fallback for languages without a registered Tree-sitter grammar."""
    lines = content.replace("\r\n", "\n").splitlines()
    kept: list[str] = []
    skipped = 0
    for idx, line in enumerate(lines, start=1):
        if _GENERIC_DECL_RE.match(line):
            if skipped > 0 and kept:
                kept.append(f"  # ... ({skipped} lines omitted)")
                skipped = 0
            kept.append(f"L{idx}: {line.rstrip()}")
        elif line.strip():
            skipped += 1
    if skipped > 0 and kept:
        kept.append(f"  # ... ({skipped} lines omitted)")
    if not kept:
        return content
    return "\n".join(kept)


# Register Python out of the box.
register_skeletonizer("python", [".py", ".pyi", ".pyw"], skeletonize_python)


def skeletonize_code(
    content: str,
    *,
    file_path: str | None = None,
    language: str | None = None,
) -> tuple[str, str]:
    """Skeletonize source code; returns (compacted_text, detected_language)."""
    lang = (language or detect_code_language(file_path, content)).lower()
    fn = _SKELETONIZERS.get(lang, skeletonize_generic)
    return fn(content), lang
