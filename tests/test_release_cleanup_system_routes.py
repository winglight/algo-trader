"""The release cleanup must not delete unrelated system-route definitions."""
import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("release_cleanup", ROOT / "docker/cleanup_source.py")
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


def test_cleanup_preserves_every_system_definition_and_runtime_reference():
    path = ROOT / "src/server/routes/system.py"
    original = ast.parse(path.read_text())
    cleaned = ast.parse(cleanup.strip_python_comments_and_docstrings(
        cleanup.disable_docs_routes(str(path), path.read_text())))
    definitions = lambda tree: {
        n.name for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert definitions(cleaned) == definitions(original)
    original_nodes = {n.name: n for n in original.body if hasattr(n, "name")}
    cleaned_nodes = {n.name: n for n in cleaned.body if hasattr(n, "name")}
    # All route/helper executable names remain identical except the docs endpoint.
    for name in original_nodes.keys() & cleaned_nodes.keys() - {"list_services"}:
        names = lambda node: {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        assert names(cleaned_nodes[name]) == names(original_nodes[name]), name
    assert "_fetch_retained_page" in definitions(cleaned)
    assert "ServiceDocsAggregator" not in {
        n.id for n in ast.walk(cleaned_nodes["list_services"]) if isinstance(n, ast.Name)
    }


def test_endpoint_replacement_does_not_depend_on_next_route_or_decorator_quotes():
    source = """from src.server.documentation import ServiceDocsAggregator
@router.get('/services')
async def list_services(request):
    return await ServiceDocsAggregator().collect()

CONSTANT = 123
async def middle_helper():
    return CONSTANT

@router.get('/elsewhere')
async def another_route():
    return await middle_helper()
"""
    cleaned = cleanup.disable_docs_routes("/app/src/server/routes/system.py", source)
    assert "CONSTANT = 123" in cleaned
    assert "async def middle_helper" in cleaned
    assert "async def another_route" in cleaned
    assert "ServiceDocsAggregator" not in cleaned
    assert cleanup.disable_docs_routes("/app/src/server/routes/system.py", cleaned) == cleaned


def test_release_keeps_authenticated_documentation_aggregation():
    path = ROOT / 'src/server/routes/__init__.py'
    transformed = cleanup.disable_docs_routes(str(path), path.read_text())
    assert 'app.include_router(docs.router)' in transformed
    source = (ROOT / 'src/server/routes/docs.py').read_text()
    assert 'dependencies=[Depends(get_current_user)]' in source
    # Only the public documentation UI is removed, not the product API.
    main = ast.parse((ROOT / 'docker/cleanup_source.py').read_text())
    strings = {node.value for node in ast.walk(main) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    assert 'server/routes/docs.py' not in strings
    assert 'server/documentation.py' not in strings
