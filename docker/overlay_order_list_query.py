"""Install only the verified list query into an existing Orders runtime image."""
import ast
import hashlib
from pathlib import Path
import sys

EXPECTED_QUERY_AST = "039026fb8435f75266255780b830f4d75305df32561fc379fa03e98e560c611a"


def query(source: str, name: str = "list_orders") -> ast.AsyncFunctionDef:
    return next(node for node in ast.parse(source).body
                if isinstance(node, ast.AsyncFunctionDef) and node.name == name)


def install(target: Path, source: Path, name: str = "list_orders", expected: str = EXPECTED_QUERY_AST) -> None:
    current = target.read_text()
    old = query(current, name)
    signature = hashlib.sha256(ast.dump(old, include_attributes=False).encode()).hexdigest()
    if signature != expected:
        raise SystemExit(f"{name} query baseline differs; refusing to replace runtime code")
    replacement = source.read_text()
    new = query(replacement, name)
    lines = current.splitlines(keepends=True)
    result = "".join(lines[:old.lineno - 1]) + ast.get_source_segment(replacement, new) + "\n" + "".join(lines[old.end_lineno:])
    compile(result, str(target), "exec")
    target.write_text(result)
    print(f"Installed {name} read query; other runtime definitions preserved")


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
