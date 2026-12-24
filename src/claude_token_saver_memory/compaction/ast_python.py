"""Tree-sitter Python AST skeletonizer with a pluggable language registry."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from claude_token_saver_memory.config import GENERIC_FALLBACK_MAX_TOKENS
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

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

_MODIFIERS = (
    r"(?:(?:pub(?:\([^)]*\))?|public|private|protected|internal|static|sealed|abstract|partial|"
    r"virtual|override|readonly|final|async|unsafe|extern(?:\s+\"\w+\")?|const|new)\s+)"
)
# A C#, Java or C++ member that starts with a modifier: a method, a constructor, or a property
# (`Name {`, `Name =>`, or the name alone when the brace is on the next line). Fields are left out.
TYPED_MEMBER_RE = re.compile(
    r"^\s*(?=(?:public|private|protected|internal|static|override|virtual|abstract|sealed|final)\s)"
    + _MODIFIERS
    + r"+(?:(?:[\w<>\[\],.?\s]{1,200}?[\s>\]?])?(?P<method>\w+)(?:<[^<>()]*>)?\s*\("
    r"|[\w<>\[\],.?\s]{1,200}?[\s>\]?](?P<property>\w+)\s*(?:\{|=>|$))"
)
_GENERIC_DECL_RE = re.compile(
    r"^\s*(?:"
    r"import\b|from\b|export\b|package\b|include\b|#include\b|"
    # An import, not C#'s `using (...)` or `using var x = ...` statement.
    r"using\s+(?:(?:static|namespace)\s+)?[\w.:]+\s*(?:=[^;(]*)?;|"
    + _MODIFIERS
    + r"*(?:def|class|interface|type|struct|enum|trait|func|function|fn|impl)\b|"
    + _MODIFIERS
    + r"*(?:record|namespace|class_name|signal)\s+\w"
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
        lines = _node_text(source_bytes, fn_node).strip().splitlines()
        out.extend(f"{indent}{ln}" if ln.strip() else "" for ln in lines)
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


MAX_AST_DEPTH = 32
_IMPORT_TYPES = {"import_statement", "import_from_statement", "future_import_statement"}
_COMPOUND_TYPES = {"if_statement", "try_statement", "with_statement"}
_CLAUSE_TYPES = {"elif_clause", "else_clause", "except_clause", "except_group_clause", "finally_clause"}


def _first_block(node: object) -> object | None:
    return next((c for c in node.named_children if c.type == "block"), None)  # type: ignore[attr-defined]


def _format_compound(source_bytes: bytes, node: object, indent: str, depth: int) -> list[str]:
    """Keep `if`/`try`/`with` blocks that contain definitions or imports, e.g.
    `if TYPE_CHECKING:` or `try: import ujson as json / except ImportError: ...`.
    Every clause header is kept (with `...` for clauses that have nothing to show) so the
    skeleton stays valid Python. Blocks with nothing to show are dropped entirely."""
    if depth >= MAX_AST_DEPTH:
        return []
    clauses = [node] + [c for c in node.named_children if c.type in _CLAUSE_TYPES]  # type: ignore[attr-defined]
    rendered: list[tuple[str, list[str]]] = []
    inner_indent = indent + "    "
    for clause in clauses:
        block = _first_block(clause)
        if block is None:
            return []
        header = " ".join(
            source_bytes[clause.start_byte : block.start_byte]  # type: ignore[attr-defined]
            .decode("utf-8", errors="replace")
            .split()
        )
        body: list[str] = []
        for c in block.named_children:  # type: ignore[attr-defined]
            if c.type in _IMPORT_TYPES:
                body.append(f"{inner_indent}{_node_text(source_bytes, c).strip()}")
            else:
                body.extend(_format_stmt(source_bytes, c, inner_indent, depth + 1))
        rendered.append((header, body))
    if not any(body for _, body in rendered):
        return []
    out: list[str] = []
    for header, body in rendered:
        out.append(f"{indent}{header}")
        out.extend(body or [f"{inner_indent}..."])
    return out


def _format_stmt(source_bytes: bytes, child: object, indent: str, depth: int = 0) -> list[str]:
    ctype = child.type  # type: ignore[attr-defined]
    if ctype in _COMPOUND_TYPES:
        return _format_compound(source_bytes, child, indent, depth)
    if ctype == "decorated_definition":
        decs = [
            _node_text(source_bytes, c)
            for c in child.named_children  # type: ignore[attr-defined]
            if c.type == "decorator"
        ]
        defn = child.child_by_field_name("definition")  # type: ignore[attr-defined]
        if defn is not None:
            if defn.type == "function_definition":
                return _format_function(source_bytes, defn, indent, decs)
            if defn.type == "class_definition":
                return _format_class(source_bytes, defn, indent, decs, depth=depth)
        return []
    if ctype == "function_definition":
        return _format_function(source_bytes, child, indent)
    if ctype == "class_definition":
        return _format_class(source_bytes, child, indent, depth=depth)
    if ctype == "type_alias_statement":
        return [f"{indent}{_compact_assignment(_node_text(source_bytes, child))}"]
    if ctype == "expression_statement" and child.named_children:  # type: ignore[attr-defined]
        inner = child.named_children[0]  # type: ignore[attr-defined]
        if inner.type in {"assignment", "type_alias_statement"}:
            return [f"{indent}{_compact_assignment(_node_text(source_bytes, inner))}"]
    return []


def _format_class(
    source_bytes: bytes,
    cls_node: object,
    indent: str,
    decorators: list[str] | None = None,
    depth: int = 0,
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
    if depth >= MAX_AST_DEPTH:
        out.append(f"{member_indent}...")
        return out

    doc_node = _extract_docstring_node(body_node)
    added_members = 0

    for child in body_node.named_children:  # type: ignore[attr-defined]
        if doc_node is not None and child.start_byte == doc_node.start_byte:
            out.append(f"{member_indent}{_truncate_docstring(_node_text(source_bytes, child), 220)}")
            added_members += 1
            continue
        formatted = _format_stmt(source_bytes, child, member_indent, depth=depth + 1)
        if formatted:
            out.extend(formatted)
            added_members += 1

    if added_members == 0:
        out.append(f"{member_indent}...")
    return out


def skeletonize_python(content: str) -> str:
    """Strip Python implementation bodies using tree-sitter-python, keeping interfaces & docstrings."""
    from tree_sitter import Parser

    source_bytes = content.replace("\r\n", "\n").encode("utf-8", errors="replace")
    parser = Parser(_get_python_language())  # type: ignore[arg-type]
    tree = parser.parse(source_bytes)
    root = tree.root_node

    out: list[str] = []
    module_doc = _extract_docstring_node(root)

    for child in root.named_children:
        if module_doc is not None and child.start_byte == module_doc.start_byte:
            out.append(_truncate_docstring(_node_text(source_bytes, child), 260))
            continue
        if child.type in _IMPORT_TYPES:
            out.append(_node_text(source_bytes, child).strip())
        else:
            out.extend(_format_stmt(source_bytes, child, ""))

    if root.has_error:
        return outline_with_errors("\n".join(out), content)
    if not out:
        return skeletonize_generic(content)
    return "\n".join(out)


NO_DECLARATIONS_NOTE = "[no declarations found; showing the start of the file]"


def skeletonize_generic(content: str) -> str:
    """Structural outline fallback for languages without a registered Tree-sitter grammar."""
    lines = content.replace("\r\n", "\n").split("\n")  # as editors count lines
    kept: list[str] = []
    skipped = 0
    for idx, line in enumerate(lines, start=1):
        if _GENERIC_DECL_RE.match(line) or TYPED_MEMBER_RE.match(line):
            if skipped > 0 and kept:
                kept.append(f"  # ... ({skipped} lines omitted)")
                skipped = 0
            kept.append(f"L{idx}: {line.rstrip()}")
        elif line.strip():
            skipped += 1
    if skipped > 0 and kept:
        kept.append(f"  # ... ({skipped} lines omitted)")
    if not kept:
        if estimate_tokens(content) <= GENERIC_FALLBACK_MAX_TOKENS:
            return content
        head, _ = truncate_to_tokens(content, GENERIC_FALLBACK_MAX_TOKENS)
        return f"{NO_DECLARATIONS_NOTE}\n{head}"
    return "\n".join(kept)


_DECLARED_NAME_RE = re.compile(
    r"^L\d+: .*?\b(?:def|class|function|interface|enum|type)\s+([A-Za-z_$][\w$]*)"
)


def outline_with_errors(outline: str, content: str) -> str:
    """Outline for a file the parser could not fully read (often one that is being edited).

    The parser drops definitions after a mistake. If the basic outline knows a name that is missing,
    use the basic one; either way, say so.
    """
    basic = skeletonize_generic(content)
    found = (_DECLARED_NAME_RE.match(line) for line in basic.split("\n"))
    known = set(re.findall(r"[\w$]+", outline))
    if all(match[1] in known for match in found if match) and outline:
        return f"[syntax error in this file; definitions near it may be missing]\n{outline}"
    return f"[syntax error in this file; basic outline]\n{basic}"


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
