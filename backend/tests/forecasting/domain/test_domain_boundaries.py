"""CD1 gates 5-8: domain isolation, one-way dependencies, vocabulary and standalone imports."""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.app.services.forecasting_domain import contracts
from src.app.services.forecasting_domain.config import ExperimentConfig

from ..conftest import DOMAIN_PKG, REPO_ROOT, RETAIL_PKG

RETAIL_VOCABULARY = re.compile(
    r"\b(stores?|products?|skus?|promos?|promotions?|promotional|prices?|pricing|retail|units_sold|shoppers?)\b",
    re.IGNORECASE,
)
INFRASTRUCTURE_MODULES = ("sqlalchemy", "fastapi", "starlette", "asyncpg", "redis", "uvicorn")


def _py_files(pkg: Path) -> list[Path]:
    return sorted(p for p in pkg.rglob("*.py") if "__pycache__" not in p.parts)


def _absolute_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append(node.module)
            elif node.level > 0 and node.module and "forecasting_retail" in node.module:
                found.append(node.module)
            elif node.level > 0:
                # relative import must stay inside the package that contains the file
                depth = len(path.relative_to(DOMAIN_PKG.parent).parts) - 1
                if node.level > depth:
                    found.append("." * node.level + (node.module or ""))
    return found


def test_packages_exist():
    assert (DOMAIN_PKG / "__init__.py").is_file()
    assert (RETAIL_PKG / "__init__.py").is_file()


@pytest.mark.parametrize("path", _py_files(DOMAIN_PKG), ids=lambda p: p.name)
def test_domain_never_imports_retail_other_domains_or_infrastructure(path):
    for module in _absolute_imports(path):
        assert "forecasting_retail" not in module, f"{path.name} imports the retail implementation"
        assert "insightops" not in module, f"{path.name} imports InsightOps"
        assert not module.startswith(INFRASTRUCTURE_MODULES), f"{path.name} imports {module}"
        assert not module.startswith("."), f"{path.name} escapes its package via {module}"
        if module.startswith("src."):
            assert path.name == "core_bridge.py", f"{path.name} reaches OIIQ core directly ({module})"
            assert module.startswith("src.ai.model_training"), f"unapproved core module {module}"


@pytest.mark.parametrize("path", _py_files(RETAIL_PKG), ids=lambda p: p.name)
def test_retail_depends_only_on_the_domain(path):
    for module in _absolute_imports(path):
        assert "insightops" not in module
        assert not module.startswith(INFRASTRUCTURE_MODULES), f"{path.name} imports {module}"
        if module.startswith("src."):
            assert module.startswith("src.app.services.forecasting_domain"), (
                f"{path.name} must reach OIIQ core through core_bridge, not {module}"
            )


@pytest.mark.parametrize("path", _py_files(DOMAIN_PKG), ids=lambda p: p.name)
def test_domain_source_has_no_retail_vocabulary(path):
    text = path.read_text(encoding="utf-8")
    hits = sorted({m.group(0).lower() for m in RETAIL_VOCABULARY.finditer(text)})
    assert not hits, f"{path.name} contains industry-specific vocabulary: {hits}"


def test_contract_field_names_are_industry_agnostic():
    models = [getattr(contracts, n) for n in dir(contracts)]
    models = [m for m in models if isinstance(m, type) and issubclass(m, contracts._Contract)]
    models.append(ExperimentConfig)
    assert len(models) >= 8
    for model in models:
        for field in model.model_fields:
            assert not RETAIL_VOCABULARY.search(field.replace("_", " ")), f"{model.__name__}.{field}"


def test_domain_imports_standalone_without_db_frontend_or_retail():
    code = (
        "import sys, importlib, pkgutil\n"
        "import src.app.services.forecasting_domain as d\n"
        "for m in pkgutil.walk_packages(d.__path__, d.__name__ + '.'):\n"
        "    importlib.import_module(m.name)\n"
        f"bad = [m for m in sys.modules if m.split('.')[0] in {INFRASTRUCTURE_MODULES!r}"
        " or 'forecasting_retail' in m or 'insightops' in m or m.startswith(('src.app.core', 'src.app.routers', 'src.app.models'))]\n"
        "assert not bad, bad\n"
        "print('ok')\n"
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "backend"))
    env.pop("DATABASE_URL", None)
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


def test_retail_imports_standalone_without_db_or_frontend():
    code = (
        "import sys, importlib, pkgutil\n"
        "import src.app.services.forecasting_retail as r\n"
        "for m in pkgutil.walk_packages(r.__path__, r.__name__ + '.'):\n"
        "    importlib.import_module(m.name)\n"
        f"bad = [m for m in sys.modules if m.split('.')[0] in {INFRASTRUCTURE_MODULES!r}"
        " or 'insightops' in m or m.startswith(('src.app.core', 'src.app.routers', 'src.app.models'))]\n"
        "assert not bad, bad\n"
        "print('ok')\n"
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "backend"))
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
