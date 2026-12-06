"""Read-only Django 6.x & Celery background tasks introspection tools and discovery helpers."""

from __future__ import annotations

import ast
import dataclasses
import importlib
import importlib.util
import inspect
import pkgutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import django
from asgiref.sync import sync_to_async
from django.apps import apps
from django.conf import settings

_SKIP_DIR_NAMES = frozenset({"migrations", "tests", "__pycache__"})
_STANDARD_TASK_ATTRS = frozenset(
    {
        "func",
        "priority",
        "backend",
        "queue_name",
        "run_after",
        "takes_context",
        "name",
        "module_path",
    }
)
_CELERY_EXTENSIONS = ("django_celery_results", "django_celery_beat")


def supports_django_tasks() -> bool:
    """Return True if the active Django version provides django.tasks (>= 6.0)."""
    return (
        django.VERSION >= (6, 0)
        and importlib.util.find_spec("django.tasks") is not None
    )


def supports_celery() -> bool:
    """Return True if celery is installed and configured/used in this Django project."""
    if importlib.util.find_spec("celery") is None:
        return False

    if "celery" in sys.modules:
        return True

    if any(k.startswith("CELERY_") for k in dir(settings)):
        return True

    installed_apps = getattr(settings, "INSTALLED_APPS", ()) or ()
    if any(ext in installed_apps for ext in _CELERY_EXTENSIONS):
        return True

    root_urlconf = getattr(settings, "ROOT_URLCONF", "") or ""
    if root_urlconf:
        root_pkg = root_urlconf.split(".")[0]
        try:
            if importlib.util.find_spec(f"{root_pkg}.celery") is not None:
                return True
        except Exception:
            pass

    return False


def supports_background_tasks() -> bool:
    """Return True if either Django 6.x tasks or Celery is available."""
    return supports_django_tasks() or supports_celery()


def _sanitize_url(url: str | None) -> str | None:
    """Mask any embedded password in a broker/backend URL."""
    if not url or not isinstance(url, str):
        return url
    try:
        parsed = urlsplit(url)
    except Exception:
        return url
    if parsed.password is None:
        return url

    user = parsed.username or ""
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    netloc = f"{user}:***@{host}{port}"
    return urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def _get_celery_app() -> Any:
    """Locate the project's Celery app, importing <root_pkg>.celery if needed."""
    from celery import Celery, current_app

    root_urlconf = getattr(settings, "ROOT_URLCONF", "") or ""
    root_pkg = root_urlconf.split(".")[0] if root_urlconf else ""

    if root_pkg:
        celery_mod_name = f"{root_pkg}.celery"
        if celery_mod_name not in sys.modules:
            try:
                if importlib.util.find_spec(celery_mod_name) is not None:
                    importlib.import_module(celery_mod_name)
            except Exception:
                pass

        for mod_name in (celery_mod_name, root_pkg):
            mod = sys.modules.get(mod_name)
            if mod is not None:
                for val in vars(mod).values():
                    if isinstance(val, Celery):
                        return val

    return current_app


def _serialize_json_value(value: Any) -> Any:
    """Convert a Python value into a JSON-serializable structure."""
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if isinstance(value, (list, tuple)):
        return [_serialize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_json_value(v) for k, v in value.items()}
    if hasattr(value, "isoformat") and callable(value.isoformat):
        return value.isoformat()
    return str(value)


def _all_subclasses(cls: type) -> set[type]:
    """Recursively collect all subclasses of ``cls`` currently loaded in memory."""
    found: set[type] = set()
    stack = list(cls.__subclasses__())
    while stack:
        sub = stack.pop()
        if sub not in found:
            found.add(sub)
            stack.extend(sub.__subclasses__())
    return found


def _file_to_module_name(file_path: Path, app_path: Path, app_name: str) -> str | None:
    """Convert a Python file path inside an app directory to a dotted module name."""
    try:
        rel = file_path.relative_to(app_path)
    except ValueError:
        return None

    parts = list(rel.parts)
    if not parts:
        return None

    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    else:
        return None

    return ".".join([app_name, *parts]) if parts else app_name


def _should_skip_path(rel_parts: tuple[str, ...]) -> bool:
    """Return True for migrations, tests, and cache paths."""
    if any(part in _SKIP_DIR_NAMES for part in rel_parts[:-1]):
        return True
    filename = rel_parts[-1]
    if filename in _SKIP_DIR_NAMES or filename == "conftest.py":
        return True
    if filename.startswith("test_") or filename.endswith("_test.py"):
        return True
    return False


def _resolve_import_from(
    current_module: str, is_package: bool, node: ast.ImportFrom
) -> str | None:
    """Resolve an ``ast.ImportFrom`` module path, including relative imports."""
    if node.level == 0:
        return node.module

    parts = current_module.split(".")
    if not is_package:
        parts = parts[:-1]
    up = node.level - 1
    if up > len(parts):
        return None
    base_parts = parts[: len(parts) - up]
    if node.module:
        base_parts.extend(node.module.split("."))
    return ".".join(base_parts) if base_parts else None


def _expr_names(node: ast.AST) -> set[str]:
    """Collect simple identifier/attribute root names from an AST expression."""
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def _analyze_file_ast(
    file_path: Path, module_name: str, is_package: bool
) -> dict[str, Any] | None:
    """Parse a Python file's AST without executing it to extract imports, classes, and factories."""
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError:
        return None

    imported_modules: set[str] = set()
    imported_symbols: dict[str, tuple[str, str]] = {}
    classes: list[tuple[str, set[str]]] = []
    functions: list[tuple[str, set[str]]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
                local_name = alias.asname or alias.name.split(".")[0]
                imported_symbols[local_name] = (alias.name, alias.name)
        elif isinstance(node, ast.ImportFrom):
            resolved_mod = _resolve_import_from(module_name, is_package, node)
            if not resolved_mod:
                continue
            imported_modules.add(resolved_mod)
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                imported_symbols[local_name] = (resolved_mod, alias.name)
        elif isinstance(node, ast.ClassDef):
            base_names: set[str] = set()
            for base in node.bases:
                base_names.update(_expr_names(base))
            classes.append((node.name, base_names))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            referenced: set[str] = set()
            for dec in node.decorator_list:
                referenced.update(_expr_names(dec))
            for body_stmt in node.body:
                referenced.update(_expr_names(body_stmt))
            functions.append((node.name, referenced))

    return {
        "module_name": module_name,
        "imported_modules": imported_modules,
        "imported_symbols": imported_symbols,
        "classes": classes,
        "functions": functions,
    }


def _find_candidate_modules_via_ast(
    target_apps: list[Any],
    seed_task_classes: set[tuple[str, str]],
    seed_task_factories: set[tuple[str, str]],
    seed_modules: set[str] | None = None,
) -> list[str]:
    """Trace Task subclasses and custom task decorators across app files using fixed-point AST analysis."""
    file_infos: list[dict[str, Any]] = []

    for app_config in target_apps:
        app_path = Path(app_config.path)
        if not app_path.is_dir():
            continue

        for py_file in sorted(app_path.rglob("*.py")):
            rel_parts = py_file.relative_to(app_path).parts
            if _should_skip_path(rel_parts):
                continue

            mod_name = _file_to_module_name(py_file, app_path, app_config.name)
            if not mod_name:
                continue

            info = _analyze_file_ast(
                py_file, mod_name, is_package=(py_file.name == "__init__.py")
            )
            if info is not None:
                file_infos.append(info)

    known_classes: set[tuple[str, str]] = set(seed_task_classes)
    known_factories: set[tuple[str, str]] = set(seed_task_factories)
    watched_modules = seed_modules or {"django.tasks", "django.tasks.base"}

    changed = True
    while changed:
        changed = False
        for info in file_infos:
            mod_name = info["module_name"]
            imported_symbols: dict[str, tuple[str, str]] = info["imported_symbols"]

            local_task_classes = {
                local
                for local, target in imported_symbols.items()
                if target in known_classes
            }
            local_task_classes.update(
                cls_name for m, cls_name in known_classes if m == mod_name
            )

            local_task_factories = {
                local
                for local, target in imported_symbols.items()
                if target in known_factories
            }
            local_task_factories.update(
                fn_name for m, fn_name in known_factories if m == mod_name
            )

            for cls_name, base_names in info["classes"]:
                if base_names & local_task_classes:
                    sym = (mod_name, cls_name)
                    if sym not in known_classes:
                        known_classes.add(sym)
                        local_task_classes.add(cls_name)
                        changed = True

            seed_locals = local_task_classes | local_task_factories
            for fn_name, referenced in info["functions"]:
                if referenced & seed_locals:
                    sym = (mod_name, fn_name)
                    if sym not in known_factories:
                        known_factories.add(sym)
                        local_task_factories.add(fn_name)
                        changed = True

    all_known_symbols = known_classes | known_factories
    candidates: list[str] = []
    for info in file_infos:
        mod_name = info["module_name"]
        imported_mods = info["imported_modules"]
        imported_syms = set(info["imported_symbols"].values())
        defines_known = any(
            (mod_name, cls_name) in known_classes for cls_name, _ in info["classes"]
        )
        if (
            bool(imported_mods & watched_modules)
            or bool(imported_syms & all_known_symbols)
            or defines_known
        ):
            candidates.append(mod_name)

    return candidates


def _import_tasks_module(
    module_name: str,
    imported_modules: dict[str, ModuleType],
    import_errors: list[dict[str, str]],
) -> None:
    """Safely import a module (and submodules if a package) and record any errors."""
    if module_name in imported_modules:
        return
    try:
        module = importlib.import_module(module_name)
        imported_modules[module_name] = module
    except Exception as exc:
        import_errors.append({"module": module_name, "error": str(exc)})
        return

    module_path = getattr(module, "__path__", None)
    if module_path is not None:
        for sub_info in pkgutil.walk_packages(module_path, prefix=f"{module_name}."):
            if sub_info.name in imported_modules:
                continue
            try:
                imported_modules[sub_info.name] = importlib.import_module(sub_info.name)
            except Exception as exc:
                import_errors.append({"module": sub_info.name, "error": str(exc)})


def _extract_django_task_entry(
    obj: Any,
    attr_name: str,
    mod_name: str,
    task_base_cls: type,
    app_labels: list[str] | None,
    include_django_apps: bool,
) -> dict[str, Any] | None:
    """Build a serialized metadata dict for a Django 6.x ``Task`` instance."""
    func = getattr(obj, "func", None)
    defining_module = (
        getattr(func, "__module__", None) if func is not None else None
    ) or mod_name

    containing_app = apps.get_containing_app_config(defining_module)
    if app_labels:
        if containing_app is None or containing_app.label not in set(app_labels):
            return None
    elif not include_django_apps and defining_module.startswith("django."):
        return None

    if containing_app is None:
        containing_app = apps.get_containing_app_config(mod_name)

    module_path = getattr(obj, "module_path", None)
    if not module_path and func is not None:
        module_path = f"{defining_module}.{func.__qualname__}"

    try:
        signature = str(inspect.signature(func)) if func is not None else None
    except (TypeError, ValueError):
        signature = None

    extra_attributes: dict[str, Any] = {}
    if type(obj) is not task_base_cls:
        if dataclasses.is_dataclass(obj):
            for dc_field in dataclasses.fields(obj):
                if (
                    not dc_field.name.startswith("_")
                    and dc_field.name not in _STANDARD_TASK_ATTRS
                ):
                    extra_attributes[dc_field.name] = _serialize_json_value(
                        getattr(obj, dc_field.name)
                    )
        if hasattr(obj, "__dict__"):
            for k, v in vars(obj).items():
                if (
                    not k.startswith("_")
                    and k not in _STANDARD_TASK_ATTRS
                    and k not in extra_attributes
                ):
                    extra_attributes[k] = _serialize_json_value(v)

    run_after = getattr(obj, "run_after", None)
    task_entry: dict[str, Any] = {
        "framework": "django_tasks",
        "app": containing_app.label if containing_app else None,
        "name": getattr(obj, "name", attr_name),
        "task_class": f"{type(obj).__module__}.{type(obj).__qualname__}",
        "module_path": module_path,
        "defined_in_module": defining_module,
        "backend": getattr(obj, "backend", None),
        "queue_name": getattr(obj, "queue_name", None),
        "priority": getattr(obj, "priority", None),
        "takes_context": bool(getattr(obj, "takes_context", False)),
        "run_after": str(run_after) if run_after is not None else None,
        "is_async": inspect.iscoroutinefunction(func) if func is not None else False,
        "signature": signature,
        "docstring": inspect.getdoc(func) if func is not None else None,
    }
    if extra_attributes:
        task_entry["extra_attributes"] = extra_attributes
    return task_entry


def _extract_celery_task_entry(
    obj: Any,
    mod_name: str,
    app_labels: list[str] | None,
    include_django_apps: bool,
) -> dict[str, Any] | None:
    """Build a serialized metadata dict for a Celery ``Task`` instance."""
    task_name = getattr(obj, "name", None) or ""
    if not include_django_apps and task_name.startswith("celery."):
        return None

    wrapped = getattr(obj, "__wrapped__", None)
    run_fn = wrapped if wrapped is not None else getattr(obj, "run", None)
    raw_fn = getattr(run_fn, "__func__", run_fn) if run_fn is not None else None

    if raw_fn is not None and getattr(raw_fn, "__module__", None):
        defining_module = raw_fn.__module__
    elif type(obj).__module__ != "celery.app.task":
        defining_module = type(obj).__module__
    else:
        defining_module = mod_name

    containing_app = apps.get_containing_app_config(defining_module)
    if app_labels:
        if containing_app is None or containing_app.label not in set(app_labels):
            return None
    elif not include_django_apps and defining_module.startswith("django."):
        return None

    if containing_app is None:
        containing_app = apps.get_containing_app_config(mod_name)

    sig_target = wrapped if wrapped is not None else run_fn
    try:
        signature = (
            str(inspect.signature(sig_target)) if sig_target is not None else None
        )
    except (TypeError, ValueError):
        signature = None

    doc_target = wrapped if wrapped is not None else (raw_fn or obj)
    module_path = (
        f"{defining_module}.{raw_fn.__qualname__}"
        if raw_fn is not None and hasattr(raw_fn, "__qualname__")
        else f"{type(obj).__module__}.{type(obj).__qualname__}"
    )

    return {
        "framework": "celery",
        "app": containing_app.label if containing_app else None,
        "name": task_name,
        "task_class": f"{type(obj).__module__}.{type(obj).__qualname__}",
        "module_path": module_path,
        "defined_in_module": defining_module,
        "backend": "celery",
        "queue_name": getattr(obj, "queue", None),
        "is_async": (
            inspect.iscoroutinefunction(raw_fn) if raw_fn is not None else False
        ),
        "signature": signature,
        "docstring": inspect.getdoc(doc_target),
        "celery_options": {
            "max_retries": getattr(obj, "max_retries", None),
            "default_retry_delay": getattr(obj, "default_retry_delay", None),
            "rate_limit": getattr(obj, "rate_limit", None),
            "ignore_result": bool(getattr(obj, "ignore_result", False)),
            "acks_late": bool(getattr(obj, "acks_late", False)),
            "time_limit": getattr(obj, "time_limit", None),
            "soft_time_limit": getattr(obj, "soft_time_limit", None),
            "bind": bool(
                getattr(obj, "__bound__", False) or getattr(obj, "bind", False)
            ),
        },
    }


async def list_task_backends() -> dict[str, Any]:
    """
    List all configured background task backends (Django 6.x TASKS and/or Celery) and their capabilities.

    Returns:
        Dictionary containing the default backend alias, backend count, and per-backend
        configuration (with any embedded broker/result credentials redacted).
    """

    @sync_to_async
    def _collect_backends() -> dict[str, Any]:
        try:
            backends_info: list[dict[str, Any]] = []
            default_backend: str | None = None

            if supports_django_tasks():
                from django.tasks import DEFAULT_TASK_BACKEND_ALIAS, task_backends

                default_backend = DEFAULT_TASK_BACKEND_ALIAS
                for alias in task_backends:
                    backend = task_backends[alias]
                    task_cls = getattr(backend, "task_class", None)
                    backends_info.append(
                        {
                            "framework": "django_tasks",
                            "alias": alias,
                            "backend_class": (
                                f"{type(backend).__module__}.{type(backend).__qualname__}"
                            ),
                            "task_class": (
                                f"{task_cls.__module__}.{task_cls.__qualname__}"
                                if task_cls is not None
                                else None
                            ),
                            "queues": sorted(
                                str(q) for q in (getattr(backend, "queues", None) or [])
                            ),
                            "enqueue_on_commit": getattr(
                                backend, "enqueue_on_commit", None
                            ),
                            "options": _serialize_json_value(
                                getattr(backend, "options", None) or {}
                            ),
                            "capabilities": {
                                "supports_defer": bool(
                                    getattr(backend, "supports_defer", False)
                                ),
                                "supports_async_task": bool(
                                    getattr(backend, "supports_async_task", False)
                                ),
                                "supports_get_result": bool(
                                    getattr(backend, "supports_get_result", False)
                                ),
                                "supports_priority": bool(
                                    getattr(backend, "supports_priority", False)
                                ),
                            },
                        }
                    )

            if supports_celery():
                celery_app = _get_celery_app()
                conf = celery_app.conf
                broker_url = _sanitize_url(
                    getattr(conf, "broker_url", None)
                    or getattr(settings, "CELERY_BROKER_URL", None)
                )
                result_backend = _sanitize_url(
                    getattr(conf, "result_backend", None)
                    or getattr(settings, "CELERY_RESULT_BACKEND", None)
                )
                installed_apps = getattr(settings, "INSTALLED_APPS", ()) or ()
                if default_backend is None:
                    default_backend = "celery"

                backends_info.append(
                    {
                        "framework": "celery",
                        "alias": "celery",
                        "app_name": getattr(celery_app, "main", None),
                        "broker_url": broker_url,
                        "result_backend": result_backend,
                        "task_default_queue": getattr(
                            conf, "task_default_queue", "celery"
                        ),
                        "task_always_eager": bool(
                            getattr(conf, "task_always_eager", False)
                        ),
                        "task_routes": _serialize_json_value(
                            getattr(conf, "task_routes", None) or {}
                        ),
                        "installed_extensions": [
                            ext for ext in _CELERY_EXTENSIONS if ext in installed_apps
                        ],
                        "capabilities": {
                            "supports_defer": True,
                            "supports_async_task": False,
                            "supports_get_result": bool(result_backend),
                            "supports_priority": True,
                        },
                    }
                )

            return {
                "default_backend": default_backend,
                "total_count": len(backends_info),
                "backends": backends_info,
            }
        except Exception as exc:
            return {"error": f"Error inspecting task backends: {exc}"}

    return await _collect_backends()


async def list_tasks(
    app_labels: list[str] | None = None,
    include_django_apps: bool = False,
    scan_all_modules: bool = False,
) -> dict[str, Any]:
    """
    Discover Django 6.x (@task / Task subclasses) and/or Celery (@shared_task / @app.task / celery.Task) tasks.

    Args:
        app_labels: Optional list of app labels to filter (e.g., ["blog", "billing"]).
        include_django_apps: Include built-in ``django.*`` / ``celery.*`` internals when True (default: False).
        scan_all_modules: When True, recursively scan app directories via AST subclass/wrapper
            propagation to discover tasks outside ``tasks.py`` (default: False).

    Returns:
        Dictionary containing discovered tasks, filter metadata, and any module import errors.
    """

    @sync_to_async
    def _discover_tasks() -> dict[str, Any]:
        try:
            use_django = supports_django_tasks()
            use_celery = supports_celery()

            django_task_cls: type | None = None
            django_task_backends: Any = None
            if use_django:
                from django.tasks import Task as DjangoTask
                from django.tasks import task_backends

                django_task_cls = DjangoTask
                django_task_backends = task_backends

            celery_task_cls: type | None = None
            celery_app: Any = None
            if use_celery:
                from celery.app.task import Task as CeleryTask

                celery_task_cls = CeleryTask
                celery_app = _get_celery_app()

            all_configs = list(apps.get_app_configs())
            if app_labels:
                label_set = set(app_labels)
                target_apps = [cfg for cfg in all_configs if cfg.label in label_set]
            elif include_django_apps:
                target_apps = all_configs
            else:
                target_apps = [
                    cfg for cfg in all_configs if not cfg.name.startswith("django.")
                ]

            target_app_names = {cfg.name for cfg in target_apps}
            modules_to_inspect: dict[str, ModuleType] = {}
            import_errors: list[dict[str, str]] = []

            # 1. Inspect already-loaded modules belonging to target apps (zero import cost)
            for mod_name, mod in list(sys.modules.items()):
                if mod is None:
                    continue
                if any(
                    mod_name == app_name or mod_name.startswith(f"{app_name}.")
                    for app_name in target_app_names
                ):
                    modules_to_inspect[mod_name] = mod

            # 2. Eagerly import conventional <app>.tasks modules/packages
            for cfg in target_apps:
                tasks_mod_name = f"{cfg.name}.tasks"
                try:
                    spec = importlib.util.find_spec(tasks_mod_name)
                except Exception as exc:
                    import_errors.append({"module": tasks_mod_name, "error": str(exc)})
                    continue
                if spec is not None:
                    _import_tasks_module(
                        tasks_mod_name, modules_to_inspect, import_errors
                    )

            # 3. Optional recursive AST-guided scan for tasks & Task subclasses anywhere in apps
            if scan_all_modules:
                seed_classes: set[tuple[str, str]] = set()
                seed_factories: set[tuple[str, str]] = set()
                seed_modules: set[str] = set()

                if django_task_cls is not None:
                    seed_classes.update(
                        {("django.tasks", "Task"), ("django.tasks.base", "Task")}
                    )
                    seed_factories.update(
                        {("django.tasks", "task"), ("django.tasks.base", "task")}
                    )
                    seed_modules.update({"django.tasks", "django.tasks.base"})
                    for sub in _all_subclasses(django_task_cls):
                        seed_classes.add((sub.__module__, sub.__name__))
                    for alias in django_task_backends:
                        task_cls = getattr(
                            django_task_backends[alias], "task_class", None
                        )
                        if task_cls is not None:
                            seed_classes.add((task_cls.__module__, task_cls.__name__))

                if celery_task_cls is not None:
                    seed_classes.update(
                        {
                            ("celery", "Task"),
                            ("celery.app.task", "Task"),
                        }
                    )
                    seed_factories.update(
                        {
                            ("celery", "shared_task"),
                            ("celery", "task"),
                        }
                    )
                    seed_modules.update({"celery", "celery.app.task"})
                    for sub in _all_subclasses(celery_task_cls):
                        seed_classes.add((sub.__module__, sub.__name__))

                candidate_modules = _find_candidate_modules_via_ast(
                    target_apps, seed_classes, seed_factories, seed_modules
                )
                for mod_name in candidate_modules:
                    if mod_name not in modules_to_inspect:
                        try:
                            modules_to_inspect[mod_name] = importlib.import_module(
                                mod_name
                            )
                        except Exception as exc:
                            import_errors.append(
                                {"module": mod_name, "error": str(exc)}
                            )

            # 4. Extract and deduplicate Task instances from modules & Celery registry
            tasks_info: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            seen_celery_names: set[str] = set()

            for mod_name in sorted(modules_to_inspect):
                module = modules_to_inspect[mod_name]
                for attr_name, obj in list(vars(module).items()):
                    if (
                        django_task_cls is not None
                        and isinstance(obj, django_task_cls)
                        and id(obj) not in seen_ids
                    ):
                        seen_ids.add(id(obj))
                        entry = _extract_django_task_entry(
                            obj,
                            attr_name,
                            mod_name,
                            django_task_cls,
                            app_labels,
                            include_django_apps,
                        )
                        if entry is not None:
                            tasks_info.append(entry)
                    elif (
                        celery_task_cls is not None
                        and isinstance(obj, celery_task_cls)
                        and id(obj) not in seen_ids
                    ):
                        seen_ids.add(id(obj))
                        entry = _extract_celery_task_entry(
                            obj, mod_name, app_labels, include_django_apps
                        )
                        if entry is not None:
                            seen_celery_names.add(entry["name"])
                            tasks_info.append(entry)

            if celery_app is not None and celery_task_cls is not None:
                for task_name, obj in list(getattr(celery_app, "tasks", {}).items()):
                    if id(obj) in seen_ids or task_name in seen_celery_names:
                        continue
                    seen_ids.add(id(obj))
                    entry = _extract_celery_task_entry(
                        obj,
                        getattr(obj, "__module__", ""),
                        app_labels,
                        include_django_apps,
                    )
                    if entry is not None:
                        seen_celery_names.add(entry["name"])
                        tasks_info.append(entry)

            tasks_info.sort(
                key=lambda item: (
                    item["framework"],
                    item["app"] or "",
                    item["defined_in_module"] or "",
                    item["name"] or "",
                )
            )

            return {
                "total_count": len(tasks_info),
                "app_filter": app_labels,
                "scan_all_modules": scan_all_modules,
                "tasks": tasks_info,
                "import_errors": import_errors,
            }
        except Exception as exc:
            return {"error": f"Error discovering tasks: {exc}"}

    return await _discover_tasks()


async def _get_celery_task_result(result_id: str) -> dict[str, Any]:
    """Retrieve a Celery AsyncResult non-blockingly."""

    @sync_to_async
    def _fetch() -> dict[str, Any]:
        from celery.result import AsyncResult

        celery_app = _get_celery_app()
        conf = celery_app.conf
        result_backend = getattr(conf, "result_backend", None) or getattr(
            settings, "CELERY_RESULT_BACKEND", None
        )
        if not result_backend:
            return {"error": "Celery result_backend is not configured."}

        try:
            res = AsyncResult(result_id, app=celery_app)
            is_ready = bool(res.ready())
            is_successful = bool(res.successful()) if is_ready else False
            is_failed = bool(res.failed()) if is_ready else False

            errors_list: list[dict[str, str]] = []
            if is_failed:
                err_obj = res.result
                errors_list.append(
                    {
                        "exception_class": (
                            type(err_obj).__name__ if err_obj is not None else "Error"
                        ),
                        "traceback": getattr(res, "traceback", "") or "",
                    }
                )

            payload: dict[str, Any] = {
                "framework": "celery",
                "id": res.id,
                "status": res.status,
                "backend": "celery",
                "is_finished": is_ready,
                "finished_at": _serialize_json_value(getattr(res, "date_done", None)),
                "worker": getattr(res, "worker", None),
                "task_name": getattr(res, "name", None),
                "errors": errors_list,
            }
            if is_ready and is_successful:
                payload["return_value"] = _serialize_json_value(res.result)
            return payload
        except Exception as exc:
            return {
                "error": f"Error retrieving Celery task result '{result_id}': {exc}"
            }

    return await _fetch()


async def get_task_result(
    result_id: str,
    backend: str = "default",
) -> dict[str, Any]:
    """
    Retrieve a task result by ID from Django 6.x ``TASKS`` or Celery's ``result_backend``.

    Args:
        result_id: Unique task result identifier.
        backend: Backend alias from ``settings.TASKS`` or ``"celery"`` (default: ``"default"``).

    Returns:
        Dictionary containing status, timestamps, errors, and return value (if finished
        successfully), or an error payload.
    """
    if backend == "celery" or (
        backend == "default" and supports_celery() and not supports_django_tasks()
    ):
        if not supports_celery():
            return {"error": "Celery is not configured in this Django project."}
        return await _get_celery_task_result(result_id)

    if not supports_django_tasks():
        return {
            "error": (
                f"Django {django.get_version()} does not support django.tasks. "
                "Use backend='celery' if querying a Celery result."
            )
        }

    from django.tasks import task_backends
    from django.tasks.exceptions import InvalidTaskBackend, TaskResultDoesNotExist

    try:
        backend_instance = task_backends[backend]
    except (InvalidTaskBackend, KeyError) as exc:
        return {"error": f"Task backend '{backend}' not found: {exc}"}

    if not getattr(backend_instance, "supports_get_result", False):
        return {
            "error": (
                f"Backend '{backend}' does not support retrieving task results "
                "(supports_get_result=False)."
            )
        }

    try:
        result = await backend_instance.aget_result(result_id)
    except TaskResultDoesNotExist:
        return {"error": f"Task result '{result_id}' not found on backend '{backend}'."}
    except NotImplementedError:
        return {
            "error": (
                f"Backend '{backend}' does not implement get_result()/aget_result()."
            )
        }
    except Exception as exc:
        return {"error": f"Error retrieving task result '{result_id}': {exc}"}

    task_obj = getattr(result, "task", None)
    errors_list = [
        {
            "exception_class": str(getattr(err, "exception_class", "")),
            "traceback": getattr(err, "traceback", ""),
        }
        for err in (getattr(result, "errors", None) or [])
    ]

    status_val = getattr(result, "status", None)
    status_str = getattr(status_val, "value", str(status_val)) if status_val else None

    payload: dict[str, Any] = {
        "framework": "django_tasks",
        "id": result.id,
        "status": status_str,
        "backend": getattr(result, "backend", backend),
        "is_finished": bool(getattr(result, "is_finished", False)),
        "attempts": getattr(result, "attempts", 0),
        "worker_ids": list(getattr(result, "worker_ids", None) or []),
        "enqueued_at": _serialize_json_value(getattr(result, "enqueued_at", None)),
        "started_at": _serialize_json_value(getattr(result, "started_at", None)),
        "last_attempted_at": _serialize_json_value(
            getattr(result, "last_attempted_at", None)
        ),
        "finished_at": _serialize_json_value(getattr(result, "finished_at", None)),
        "task": (
            {
                "name": getattr(task_obj, "name", None),
                "module_path": getattr(task_obj, "module_path", None),
                "queue_name": getattr(task_obj, "queue_name", None),
                "priority": getattr(task_obj, "priority", None),
            }
            if task_obj is not None
            else None
        ),
        "errors": errors_list,
    }

    if payload["is_finished"] and not errors_list:
        try:
            payload["return_value"] = _serialize_json_value(result.return_value)
        except ValueError:
            payload["return_value"] = None

    return payload
