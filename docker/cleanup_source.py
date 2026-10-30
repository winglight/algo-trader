import os
import sys
import ast
import re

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

def disable_docs_routes(path, text):
    text = re.sub(r"(?m)^(\s*)(docs_url|redoc_url|openapi_url)=settings\.[A-Za-z_][A-Za-z0-9_]*,\s*$", r"\1\2=None,", text)
    text = re.sub(r"(?m)^(\s*)(docs_url|redoc_url|openapi_url)=api_settings\.[A-Za-z_][A-Za-z0-9_]*,\s*$", r"\1\2=None,", text)
    if path.endswith("/src/server/routes/system.py"):
        text = re.sub(r"(?m)^from src\.server\.documentation import ServiceDocsAggregator\n", "", text)
        # Replace only the documentation endpoint, never the source interval
        # before /logs: unrelated runtime helpers may live between routes.
        tree = ast.parse(text)
        endpoint = next(
            (node for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name == "list_services"),
            None,
        )
        if endpoint is not None:
            start = min([endpoint.lineno] + [
                decorator.lineno for decorator in endpoint.decorator_list
            ]) - 1
            lines = text.splitlines(keepends=True)
            replacement = (
                '@router.get("/services", summary="List downstream services")\n'
                'async def list_services(request: Request) -> dict:\n'
                '    discovery_snapshot = getattr(request.app.state, "service_discovery_snapshot", None)\n'
                '    services = discovery_snapshot if isinstance(discovery_snapshot, dict) else {}\n'
                '    return {"services": services, "discovery": discovery_snapshot}\n'
            )
            text = "".join(lines[:start]) + replacement + "".join(lines[endpoint.end_lineno:])
    lines = text.splitlines()
    out = []
    skipping = False
    paren = 0
    for line in lines:
        stripped = line.strip()
        if stripped in {
            "from .docs_ui import configure_docs_ui, configure_redoc_docs",
            "from src.server.docs_ui import configure_docs_ui, configure_redoc_docs",
            "from src.server.docs_ui import configure_redoc_docs",
        }:
            continue
        if path.endswith("/src/server/routes/__init__.py") and stripped in {"docs,", "app.include_router(docs.router)"}:
            continue
        if not skipping and "configure_redoc_docs(" in line:
            if line.lstrip().startswith("def configure_redoc_docs("):
                out.append(line)
                continue
            skipping = True
            paren = line.count("(") - line.count(")")
            continue
        if not skipping and "configure_docs_ui(" in line:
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

    return text

def process_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return
    content = disable_docs_routes(path, content)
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
        if "__pycache__" in dirnames:
            pycache_path = os.path.join(dirpath, "__pycache__")
            for cache_dirpath, cache_dirnames, cache_filenames in os.walk(pycache_path, topdown=False):
                for cache_name in cache_filenames:
                    try:
                        os.remove(os.path.join(cache_dirpath, cache_name))
                    except OSError:
                        pass
                for cache_name in cache_dirnames:
                    try:
                        os.rmdir(os.path.join(cache_dirpath, cache_name))
                    except OSError:
                        pass
            try:
                os.rmdir(pycache_path)
            except OSError:
                pass
            dirnames.remove("__pycache__")
        for name in filenames:
            if name.endswith(".py"):
                process_file(os.path.join(dirpath, name))
    for relative_path in (
        "server/docs_ui.py",
        "server/documentation.py",
        "server/routes/docs.py",
    ):
        path = os.path.join(root, relative_path)
        if os.path.exists(path):
            os.remove(path)
    try:
        os.remove(__file__)
    except OSError:
        pass

if __name__ == "__main__":
    main()
