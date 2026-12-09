"""Tests for the Modal BigQuery sync entrypoint configuration."""

from __future__ import annotations

import ast
import importlib.util
import logging
import sys
import tomllib
from pathlib import Path

MODAL_ENTRYPOINT_PATH = Path("modal_app.py")
PYPROJECT_PATH = Path("pyproject.toml")


def test_modal_entrypoint_uses_aej_dlt_bigquery_secret() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    secret_name = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "SECRET_NAME":
                    secret_name = ast.literal_eval(node.value)

    assert secret_name == "aej-dlt-bq-sync"


def test_modal_entrypoint_uses_separate_netlify_secret() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    secret_name = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "NETLIFY_SECRET_NAME":
                    secret_name = ast.literal_eval(node.value)

    assert secret_name == "aej-dlt-netlify"


def test_modal_entrypoint_uses_separate_resend_secret() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    secret_name = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "RESEND_SECRET_NAME":
                    secret_name = ast.literal_eval(node.value)

    assert secret_name == "aej-dlt-resend"


def test_modal_entrypoint_uses_separate_stripe_secret() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    secret_name = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "STRIPE_SECRET_NAME":
                    secret_name = ast.literal_eval(node.value)

    assert secret_name == "aej-dlt-stripe"


def test_modal_entrypoint_uses_separate_healthchecks_secret() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    secret_name = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "HEALTHCHECKS_SECRET_NAME":
                    secret_name = ast.literal_eval(node.value)

    assert secret_name == "aej-dlt-healthchecks"


def test_healthchecks_secret_declares_its_required_key(monkeypatch) -> None:
    """Modal validates required_keys at deploy time, not at 05:45 UTC."""
    from aej_dlt.healthcheck import HEALTHCHECK_URL_ENV

    _FakeSecret.calls.clear()
    module = _load_modal_entrypoint(monkeypatch)

    required_keys = {name: kwargs.get("required_keys") for name, kwargs in _FakeSecret.calls}

    assert required_keys[module.HEALTHCHECKS_SECRET_NAME] == [HEALTHCHECK_URL_ENV]


def test_modal_entrypoint_exposes_deployed_functions_and_local_cli() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    deployed_functions = [
        node.name for node in functions.values() if _has_app_decorator(node, "function")
    ]
    local_entrypoints = [
        node.name for node in functions.values() if _has_app_decorator(node, "local_entrypoint")
    ]

    assert deployed_functions == ["sync", "sync_daily"]
    assert local_entrypoints == ["main"]
    assert _boolean_default(functions["sync"], "full_refresh") is False
    assert _boolean_default(functions["main"], "full_refresh") is False


def test_sync_all_runs_every_pipeline(monkeypatch, tmp_path) -> None:
    module = _load_modal_entrypoint(monkeypatch)
    calls = []

    def sync_bigquery(repo_root, *, full_refresh):
        calls.append(("repo_content", repo_root, full_refresh))
        return "repo load info"

    def sync_netlify_forms(*, full_refresh):
        calls.append(("netlify_forms", full_refresh))
        return "netlify load info"

    def sync_resend_broadcasts(*, full_refresh):
        calls.append(("resend_broadcasts", full_refresh))
        return "resend load info"

    def sync_stripe(*, full_refresh):
        calls.append(("stripe", full_refresh))
        return "stripe load info"

    monkeypatch.setattr("aej_dlt.sync_bigquery.sync_bigquery", sync_bigquery)
    monkeypatch.setattr("aej_dlt.netlify_forms.sync_netlify_forms", sync_netlify_forms)
    monkeypatch.setattr("aej_dlt.resend_broadcasts.sync_resend_broadcasts", sync_resend_broadcasts)
    monkeypatch.setattr("aej_dlt.stripe_data.sync_stripe", sync_stripe)

    result = module._sync_all(tmp_path, full_refresh=True)

    assert result == {
        "repo_content": "repo load info",
        "netlify_forms": "netlify load info",
        "resend_broadcasts": "resend load info",
        "stripe": "stripe load info",
    }
    assert calls == [
        ("repo_content", tmp_path, True),
        ("netlify_forms", True),
        ("resend_broadcasts", True),
        ("stripe", True),
    ]


def test_sync_daily_all_runs_every_daily_pipeline(monkeypatch) -> None:
    module = _load_modal_entrypoint(monkeypatch)

    monkeypatch.setattr(
        "aej_dlt.url_inspection.sync_url_inspections",
        lambda: {"url_inspection": "expected=2 successful=2 failed=0"},
    )

    assert module._sync_daily_all() == {"url_inspection": "expected=2 successful=2 failed=0"}


def test_sync_daily_pings_its_own_healthcheck(monkeypatch) -> None:
    module = _load_modal_entrypoint(monkeypatch)
    calls = []

    def run_with_healthcheck(run, *, ping_url):
        calls.append(ping_url)
        return run()

    monkeypatch.setenv(module.DAILY_HEALTHCHECK_URL_ENV, "https://hc.example/daily")
    monkeypatch.setattr("aej_dlt.healthcheck.run_with_healthcheck", run_with_healthcheck)
    monkeypatch.setattr(module, "_sync_daily_all", lambda: {"url_inspection": "ok"})

    assert module.sync_daily() == {"url_inspection": "ok"}
    assert calls == ["https://hc.example/daily"]


def test_scheduled_sync_wraps_the_run_in_a_healthcheck(monkeypatch) -> None:
    module = _load_modal_entrypoint(monkeypatch)
    calls = []

    def run_with_healthcheck(run):
        calls.append("healthcheck")
        return run()

    def sync_from_fresh_clone(*, full_refresh):
        calls.append(("sync_from_fresh_clone", full_refresh))
        return "load info"

    monkeypatch.setattr("aej_dlt.healthcheck.run_with_healthcheck", run_with_healthcheck)
    monkeypatch.setattr(module, "_sync_from_fresh_clone", sync_from_fresh_clone)

    assert module.sync(full_refresh=True) == "load info"
    assert calls == ["healthcheck", ("sync_from_fresh_clone", True)]


def test_local_cli_entrypoint_does_not_ping_healthchecks() -> None:
    source = MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    main_block = next(
        node
        for node in tree.body
        if isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"
    )

    assert "run_with_healthcheck" not in ast.unparse(main_block)


def test_clone_repo_uses_git_askpass_for_github_token(monkeypatch, tmp_path) -> None:
    module = _load_modal_entrypoint(monkeypatch)
    calls = []

    def fake_run(args, *, check, env=None):
        calls.append({"args": args, "check": check, "env": env})
        askpass_path = Path(env["GIT_ASKPASS"])

        assert askpass_path.exists()
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GITHUB_TOKEN_AEJ"] == "super-secret-token"
        assert "super-secret-token" not in askpass_path.read_text(encoding="utf-8")
        assert "super-secret-token" not in " ".join(args)

    module._clone_repo(
        "https://github.com/kingfink/analytics-engineering-jobs.git",
        tmp_path / "analytics-engineering-jobs",
        github_token="super-secret-token",
        run_command=fake_run,
    )

    assert calls[0]["args"] == [
        "git",
        "clone",
        "https://github.com/kingfink/analytics-engineering-jobs.git",
        str(tmp_path / "analytics-engineering-jobs"),
    ]
    assert calls[0]["check"] is True


def test_bigquery_storage_dependency_is_available_in_package_and_modal_image() -> None:
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]

    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))

    assert "google-cloud-bigquery-storage==2.37.0" in dependencies
    assert "pip_install_from_pyproject" in _chained_call_names(_modal_image_expression(tree))
    assert not _modal_pip_install_packages(tree)


def test_modal_image_adds_local_package_source() -> None:
    tree = ast.parse(MODAL_ENTRYPOINT_PATH.read_text(encoding="utf-8"))
    image_calls = _chained_call_names(_modal_image_expression(tree))

    assert image_calls.index("apt_install") < image_calls.index("pip_install_from_pyproject")
    assert "add_local_python_source" in image_calls


def test_configure_logging_lowers_existing_modal_handler_to_info(monkeypatch) -> None:
    module = _load_modal_entrypoint(monkeypatch)
    root = logging.getLogger()
    original_level = root.level
    original_handlers = list(root.handlers)
    handler = logging.Handler()
    handler.setLevel(logging.WARNING)

    try:
        root.handlers = [handler]
        root.setLevel(logging.WARNING)

        module._configure_logging()

        assert root.level == logging.INFO
        assert handler.level == logging.INFO
    finally:
        root.handlers = original_handlers
        root.setLevel(original_level)


def _modal_image_expression(tree: ast.Module) -> ast.AST:
    return next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and target.id == "image"
    )


def _chained_call_names(node: ast.AST) -> list[str]:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return []

    return [*_chained_call_names(node.func.value), node.func.attr]


def _modal_pip_install_packages(tree: ast.Module) -> list[str]:
    packages = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "pip_install"
        ):
            packages.extend(ast.literal_eval(arg) for arg in node.args)
    return packages


def _has_app_decorator(node: ast.FunctionDef, decorator_name: str) -> bool:
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        if not isinstance(decorator.func, ast.Attribute):
            continue
        if decorator.func.attr == decorator_name:
            return True
    return False


def _boolean_default(node: ast.FunctionDef, argument_name: str) -> bool | None:
    positional_args = node.args.args
    defaults = node.args.defaults
    default_by_name = {
        argument.arg: default
        for argument, default in zip(
            positional_args[-len(defaults) :],
            defaults,
            strict=True,
        )
    }
    default = default_by_name.get(argument_name)
    if isinstance(default, ast.Constant) and isinstance(default.value, bool):
        return default.value
    return None


def _load_modal_entrypoint(monkeypatch):
    monkeypatch.setitem(sys.modules, "modal", _FakeModal)
    spec = importlib.util.spec_from_file_location(
        "_modal_app_test",
        MODAL_ENTRYPOINT_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeImage:
    @classmethod
    def debian_slim(cls, **kwargs):
        return cls()

    def apt_install(self, *packages):
        return self

    def pip_install(self, *packages):
        return self

    def pip_install_from_pyproject(self, *args, **kwargs):
        return self

    def add_local_dir(self, *args, **kwargs):
        return self

    def add_local_python_source(self, *args, **kwargs):
        return self


class _FakeSecret:
    calls: list[tuple[str, dict]] = []

    @classmethod
    def from_name(cls, name, **kwargs):
        cls.calls.append((name, kwargs))
        return cls()


class _FakeApp:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def function(self, **kwargs):
        def decorator(func):
            return func

        return decorator

    def local_entrypoint(self):
        def decorator(func):
            return func

        return decorator


class _FakeCron:
    def __init__(self, *args, **kwargs) -> None:
        pass


class _FakeModal:
    App = _FakeApp
    Cron = _FakeCron
    Image = _FakeImage
    Secret = _FakeSecret
