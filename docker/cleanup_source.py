import os
import re
import sys
import ast

def _ensure_nonempty_body(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if not node.body:
            node.body = [ast.Pass()]

def remove_docstrings(node):
    for child in ast.iter_child_nodes(node):
        remove_docstrings(child)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            if getattr(child, "body", None) and isinstance(child.body[0], ast.Expr) and isinstance(child.body[0].value, ast.Constant) and isinstance(child.body[0].value.value, str):
                child.body = child.body[1:]
            _ensure_nonempty_body(child)

def strip_python_comments_and_docstrings(text):
    try:
        tree = ast.parse(text)
        remove_docstrings(tree)
        return ast.unparse(tree)
    except Exception:
        return text

def disable_docs_routes(text):
    lines = text.splitlines()
    out = []
    skipping = False
    paren = 0
    for line in lines:
        if not skipping and "configure_redoc_docs(" in line:
            if line.lstrip().startswith("def configure_redoc_docs("):
                out.append(line)
                continue
            skipping = True
            paren = line.count("(") - line.count(")")
            continue
        if skipping:
            paren += line.count("(")
            paren -= line.count(")")
            if paren <= 0:
                skipping = False
            continue
        out.append(line)
    text = "\n".join(out)

    pattern = re.compile(r"(?m)^(?P<indent>\s*)openapi_url\s*=\s*(?P<value>.*?)(?P<trail>,\s*)?$")

    def _repl(m: re.Match) -> str:
        indent = m.group("indent") or ""
        trail = m.group("trail") or ""
        return f"{indent}openapi_url=None{trail}"

    text = pattern.sub(_repl, text)
    return text

def process_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return
    content = disable_docs_routes(content)
    content = strip_python_comments_and_docstrings(content)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception:
        return

def main():
    root = "/app/src"
    if len(sys.argv) > 1:
        root = sys.argv[1]
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(".py"):
                process_file(os.path.join(dirpath, name))

if __name__ == "__main__":
    main()