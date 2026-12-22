"""Cross-version, order-preserving executable AST fingerprints for host scorers."""

import ast
import hashlib
import json
from pathlib import Path
from typing import Any


def _strip_docstrings(node: ast.AST) -> None:
    if (
        isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        trimmed = node.body[1:]
        node.body = trimmed if trimmed or isinstance(node, ast.Module) else [ast.Pass()]
    for child in ast.iter_child_nodes(node):
        _strip_docstrings(child)


def _encode(value: Any) -> Any:
    if isinstance(value, ast.AST):
        fields = {
            name: _encode(item)
            for name, item in ast.iter_fields(value)
            if not (name == "type_params" and item == [])
        }
        return {"$ast": type(value).__name__, **fields}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return {"$float": repr(value)}
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    if isinstance(value, complex):
        return {"$complex": repr(value)}
    if value is Ellipsis:
        return {"$ellipsis": True}
    raise TypeError(f"Unsupported AST literal type: {type(value).__name__}")


def _canonical_ast(path: Path) -> Any:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    _strip_docstrings(tree)
    return _encode(tree)


def canonical_module_ast_sha256(path: Path) -> str:
    """Hash the docstring-free executable AST of a module and this fingerprinter in source order."""
    payload = json.dumps(
        ["ast-v1", _canonical_ast(Path(__file__)), _canonical_ast(path)],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()
