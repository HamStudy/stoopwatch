"""Verify the installable shim stays outside Sentry's owned code and assets.

Set STOOPWATCH_SHIM_WHEEL to the release wheel and STOOPWATCH_SENTRY_SOURCE to
an unmodified Sentry 26.11.0 checkout for artifact/native-template checks. These
checks deliberately do not claim a running, fully installed Sentry deployment.
"""

import ast
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]
STOCK_FILES = {
    "src/sentry/templatetags/sentry_assets.py": "30dfc7b1ce0a8fba7779259a0247e24c48be6cb290d5e7ddd80d6cbe35b016ed",
    "src/sentry/templates/sentry/layout.html": "bdb3f9076d33ea0f4b1afbc0728d79cecc5bbd89acb50900bf9a6e7c9b40e8f1",
}


@pytest.fixture
def wheel():
    configured = os.getenv("STOOPWATCH_SHIM_WHEEL")
    if not configured:
        pytest.skip("Set STOOPWATCH_SHIM_WHEEL to the built release wheel")
    path = Path(configured)
    assert path.is_file(), f"Release wheel not found: {path}"
    return path


@pytest.fixture
def stock_source():
    configured = os.getenv("STOOPWATCH_SENTRY_SOURCE")
    if not configured:
        pytest.skip("Set STOOPWATCH_SENTRY_SOURCE to unmodified Sentry 26.11.0")
    root = Path(configured)
    for relative, expected in STOCK_FILES.items():
        assert hashlib.sha256((root / relative).read_bytes()).hexdigest() == expected, relative
    return root


def test_shim_wheel_contains_only_its_own_namespace(wheel):
    metadata = tomllib.loads((ROOT / "shim/pyproject.toml").read_text())["project"]
    dist_info = f"stoopwatch_sentry_shim-{metadata['version']}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert names
        for name in names:
            path = Path(name)
            assert not path.is_absolute() and ".." not in path.parts
            assert path.parts[0] in {"stoopwatch_sentry", dist_info}, name
            assert not name.endswith((".pth", ".patch", ".pyc")), name
        assert {"stoopwatch_sentry/settings.html", "stoopwatch_sentry/launcher.js"} <= set(names)
        package_metadata = archive.read(f"{dist_info}/METADATA").decode()
        assert "Requires-Dist:" not in package_metadata


def test_wheel_install_does_not_change_existing_sentry_files(wheel, tmp_path):
    site_packages = tmp_path / "site-packages"
    sentry = site_packages / "sentry"
    files = {
        "__init__.py": b"# existing native Sentry package\n",
        "seer/agent/client.py": b"# existing native Seer implementation\n",
        "static/sentry/dist/entrypoints/app.js": b"/* existing compiled Sentry */\n",
    }
    for name, content in files.items():
        path = sentry / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    if importlib.util.find_spec("pip"):
        command = [sys.executable, "-m", "pip", "install", "--no-index", "--no-deps", "--no-compile"]
    elif installer := shutil.which("uv"):
        command = [installer, "pip", "install", "--offline", "--no-deps", "--python", sys.executable]
    else:
        pytest.skip("The wheel installation check requires pip or uv")
    subprocess.run(
        [*command, "--target", str(site_packages), str(wheel)], check=True, capture_output=True,
        env={**os.environ, "UV_CACHE_DIR": str(tmp_path / "uv-cache")},
    )
    after = {str(path.relative_to(sentry)): path.read_bytes() for path in sentry.rglob("*") if path.is_file()}
    assert after == files
    assert (site_packages / "stoopwatch_sentry/launcher.js").is_file()
    assert not list(site_packages.glob("*.pth"))


def test_image_recipe_installs_only_the_separate_package():
    recipe = (ROOT / "deploy/sentry/Dockerfile").read_text()
    instructions = "\n".join(line for line in recipe.splitlines() if not line.lstrip().startswith("#"))
    assert "/usr/src/sentry" not in instructions
    assert "--no-deps --no-index" in instructions
    assert "COPY dist/sentry-shim/stoopwatch_sentry_shim-*.whl" in instructions
    assert "COPY --from=shim-install /tmp/stoopwatch-site-packages/ ${SENTRY_SITE_PACKAGES}/" in instructions
    assert not (ROOT / "deploy/sentry/frontend").exists()
    assert not list((ROOT / "deploy").rglob("*.patch"))
    assert not (ROOT / "shim/src/sentry").exists()


def configured_settings(monkeypatch, tmp_path, *, enabled):
    key = tmp_path / "public.pem"
    key.write_text("fixture public key")
    for name, value in {
        "STOOPWATCH_ENABLED": str(enabled).lower(),
        "STOOPWATCH_URL": "http://stoopwatch.test:8080",
        "SEER_API_SHARED_SECRET": "fixture-api",
        "SEER_RPC_SHARED_SECRET": "fixture-rpc",
        "SCM_RPC_SHARED_SECRET": "fixture-scm",
        "STOOPWATCH_GIT_PUBLIC_KEY_FILE": str(key),
    }.items():
        monkeypatch.setenv(name, value)
    values = {
        "INSTALLED_APPS": ("existing_app",), "ROOT_URLCONF": "sentry.conf.urls",
        "INJECTED_SCRIPT_ASSETS": ["/existing-extension.js"],
        "SEER_RPC_SHARED_SECRET": ["previous-seer-key"],
        "SCM_RPC_SHARED_SECRET": ["previous-scm-key"],
        "SCM_GIT_GRANT_PUBLIC_KEYS": ["previous-public-key"],
        "SENTRY_FEATURES": {"organizations:existing-feature": True},
        "TEMPLATES": [{"BACKEND": "django.template.backends.django.DjangoTemplates",
                       "DIRS": ["/native/templates"], "APP_DIRS": True,
                       "OPTIONS": {"context_processors": ["native.processor"]}}],
    }
    config = ROOT / "deploy/sentry/stoopwatch.conf.py"
    exec(compile(config.read_text(), str(config), "exec"), values)
    return values


@pytest.mark.parametrize("enabled", [True, False])
def test_configuration_preserves_existing_extensions_and_key_rotation(monkeypatch, tmp_path, enabled):
    values = configured_settings(monkeypatch, tmp_path, enabled=enabled)
    assert values["INJECTED_SCRIPT_ASSETS"][0] == "/existing-extension.js"
    assert len(values["INJECTED_SCRIPT_ASSETS"]) == (2 if enabled else 1)
    assert values["SEER_RPC_SHARED_SECRET"] == ["previous-seer-key", "fixture-rpc"]
    assert values["SCM_RPC_SHARED_SECRET"] == ["previous-scm-key", "fixture-scm"]
    assert values["SCM_GIT_GRANT_PUBLIC_KEYS"] == ["previous-public-key", "fixture public key"]
    assert values["SENTRY_FEATURES"]["organizations:existing-feature"]
    assert values["SENTRY_FEATURES"]["organizations:seer-public-rpc"]
    assert values["INSTALLED_APPS"][0] == "existing_app"
    engine = values["TEMPLATES"][0]
    assert engine["DIRS"] == ["/native/templates"]
    assert engine["OPTIONS"] == {"context_processors": ["native.processor"]}
    assert engine["BACKEND"] == ("stoopwatch_sentry.template_backend.StoopwatchDjangoTemplates"
                                 if enabled else "django.template.backends.django.DjangoTemplates")
    if enabled:
        assert engine["NAME"] == "django"
        assert values["SENTRY_FEATURES"]["organizations:autofix-page"]
        assert values["SENTRY_FEATURES"]["organizations:seer-automations"]
        assert values["SENTRY_FEATURES"]["organizations:seer-scheduled-automations"] is False


def test_stock_sentry_template_renders_extension_with_native_csp_nonce(stock_source, monkeypatch, tmp_path):
    from django import template
    from django.template.base import token_kwargs

    values = configured_settings(monkeypatch, tmp_path, enabled=True)
    path = stock_source / "src/sentry/templatetags/sentry_assets.py"
    tree = ast.parse(path.read_text())
    names = {"_context_value", "_has_csp_nonce", "script", "injected_script_assets", "ScriptNode"}
    selected = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    # Execute the unchanged native tag implementation, with only its settings
    # boundary supplied here. This avoids booting Sentry's service dependencies.
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                              *selected], type_ignores=[])
    library = template.Library()
    namespace = {"template": template, "register": library, "settings": SimpleNamespace(**values),
                 "token_kwargs": token_kwargs, "re": re}
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    layout = (stock_source / "src/sentry/templates/sentry/layout.html").read_text()
    start = layout.index("{% injected_script_assets as injected_assets %}")
    end = layout.index("{% endfor %}", start) + len("{% endfor %}")
    engine = template.Engine()
    engine.template_libraries["sentry_assets"] = library
    rendered = engine.from_string("{% load sentry_assets %}" + layout[start:end]).render(
        template.Context({"request": SimpleNamespace(csp_nonce="native-csp-nonce")})
    )
    assert rendered.count('nonce="native-csp-nonce"') == 2
    assert 'src="/existing-extension.js"' in rendered
    assert f'src="{values["INJECTED_SCRIPT_ASSETS"][-1]}"' in rendered
