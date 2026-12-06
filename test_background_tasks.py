"""Unit tests for Django 6.x background task introspection tools."""

from __future__ import annotations

import datetime
import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import django
import pytest

from django_ai_boost.background_tasks import (
    _find_candidate_modules_via_ast,
    get_task_result,
    list_task_backends,
    list_tasks,
    supports_background_tasks,
)


def _install_fake_django_tasks(
    monkeypatch: pytest.MonkeyPatch,
    backends: dict[str, Any],
) -> type:
    """Install a lightweight fake django.tasks package in sys.modules for <6.0 testing."""

    class InvalidTaskBackend(Exception):
        pass

    class TaskResultDoesNotExist(Exception):
        pass

    @dataclass
    class FakeTask:
        func: Any
        priority: int = 0
        backend: str = "default"
        queue_name: str = "default"
        run_after: Any = None
        takes_context: bool = False

        @property
        def name(self) -> str:
            return self.func.__name__

        @property
        def module_path(self) -> str:
            return f"{self.func.__module__}.{self.func.__qualname__}"

    def fake_task(
        *,
        priority: int = 0,
        queue_name: str = "default",
        backend: str = "default",
        takes_context: bool = False,
    ):
        def decorator(func: Any) -> FakeTask:
            return FakeTask(
                func=func,
                priority=priority,
                backend=backend,
                queue_name=queue_name,
                takes_context=takes_context,
            )

        return decorator

    class FakeBackendHandler:
        def __init__(self, mapping: dict[str, Any]) -> None:
            self._mapping = mapping

        def __iter__(self):
            return iter(self._mapping)

        def __getitem__(self, alias: str) -> Any:
            if alias not in self._mapping:
                raise InvalidTaskBackend(f"Unknown backend '{alias}'")
            return self._mapping[alias]

    tasks_mod = ModuleType("django.tasks")
    tasks_mod.DEFAULT_TASK_BACKEND_ALIAS = "default"
    tasks_mod.Task = FakeTask
    tasks_mod.task = fake_task
    tasks_mod.task_backends = FakeBackendHandler(backends)

    exc_mod = ModuleType("django.tasks.exceptions")
    exc_mod.InvalidTaskBackend = InvalidTaskBackend
    exc_mod.TaskResultDoesNotExist = TaskResultDoesNotExist
    tasks_mod.exceptions = exc_mod

    monkeypatch.setitem(sys.modules, "django.tasks", tasks_mod)
    monkeypatch.setitem(sys.modules, "django.tasks.exceptions", exc_mod)
    return FakeTask


def test_supports_background_tasks_checks_django_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(django, "VERSION", (5, 2, 7, "final", 0))
    assert supports_background_tasks() is False

    monkeypatch.setattr(django, "VERSION", (6, 0, 0, "final", 0))
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: object() if name == "django.tasks" else None,
    )
    assert supports_background_tasks() is True


@pytest.mark.asyncio
async def test_list_task_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass
    class CustomTask:
        func: Any

    immediate = SimpleNamespace(
        alias="default",
        task_class=CustomTask,
        queues={"default", "emails"},
        enqueue_on_commit=True,
        options={"MAX_RETRIES": 3},
        supports_defer=False,
        supports_async_task=True,
        supports_get_result=False,
        supports_priority=True,
    )
    _install_fake_django_tasks(monkeypatch, {"default": immediate})

    result = await list_task_backends()
    assert result["default_backend"] == "default"
    assert result["total_count"] == 1
    backend = result["backends"][0]
    assert backend["alias"] == "default"
    assert backend["queues"] == ["default", "emails"]
    assert backend["enqueue_on_commit"] is True
    assert backend["options"] == {"MAX_RETRIES": 3}
    assert backend["capabilities"] == {
        "supports_defer": False,
        "supports_async_task": True,
        "supports_get_result": False,
        "supports_priority": True,
    }


@pytest.mark.asyncio
async def test_get_task_result_errors_and_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass
    class FakeResult:
        id: str
        status: Any
        backend: str
        is_finished: bool
        attempts: int
        worker_ids: list[str]
        enqueued_at: datetime.datetime
        started_at: datetime.datetime | None
        last_attempted_at: datetime.datetime | None
        finished_at: datetime.datetime | None
        task: Any
        errors: list[Any] = field(default_factory=list)
        return_value: Any = None

    FakeTask = _install_fake_django_tasks(monkeypatch, {})
    from django.tasks import task_backends
    from django.tasks.exceptions import TaskResultDoesNotExist

    def sample_fn(x: int) -> int:
        return x * 2

    sample_task = FakeTask(func=sample_fn, queue_name="high", priority=10)
    now = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
    stored = FakeResult(
        id="res-123",
        status=SimpleNamespace(value="SUCCESSFUL"),
        backend="worker",
        is_finished=True,
        attempts=1,
        worker_ids=["w-1"],
        enqueued_at=now,
        started_at=now,
        last_attempted_at=now,
        finished_at=now,
        task=sample_task,
        return_value={"ok": True},
    )

    class UnsupportedBackend:
        supports_get_result = False

    class SupportedBackend:
        supports_get_result = True

        async def aget_result(self, result_id: str) -> FakeResult:
            if result_id == "res-123":
                return stored
            raise TaskResultDoesNotExist(result_id)

    task_backends._mapping = {
        "default": UnsupportedBackend(),
        "worker": SupportedBackend(),
    }

    missing_backend = await get_task_result("res-123", backend="unknown")
    assert "error" in missing_backend

    unsupported = await get_task_result("res-123", backend="default")
    assert "supports_get_result=False" in unsupported["error"]

    not_found = await get_task_result("does-not-exist", backend="worker")
    assert "not found" in not_found["error"]

    success = await get_task_result("res-123", backend="worker")
    assert success["id"] == "res-123"
    assert success["status"] == "SUCCESSFUL"
    assert success["is_finished"] is True
    assert success["return_value"] == {"ok": True}
    assert success["task"]["queue_name"] == "high"
    assert success["task"]["priority"] == 10


def test_ast_subclass_and_decorator_propagation(tmp_path: Path) -> None:
    """Multi-hop Task subclasses and custom decorators without direct django.tasks imports are traced."""
    core_dir = tmp_path / "core_app"
    billing_dir = tmp_path / "billing_app"
    core_dir.mkdir()
    billing_dir.mkdir()

    (core_dir / "__init__.py").write_text("", encoding="utf-8")
    (core_dir / "base_tasks.py").write_text(
        "from django.tasks import Task, task\n"
        "class ProjectTask(Task):\n"
        "    pass\n"
        "def project_task(**kwargs):\n"
        "    return task(**kwargs)\n",
        encoding="utf-8",
    )

    (billing_dir / "__init__.py").write_text("", encoding="utf-8")
    (billing_dir / "jobs.py").write_text(
        "from core_app.base_tasks import ProjectTask\n"
        "class BillingTask(ProjectTask):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (billing_dir / "custom_work.py").write_text(
        "from core_app.base_tasks import project_task\n"
        "@project_task(queue_name='billing')\n"
        "def charge_invoice():\n"
        "    pass\n",
        encoding="utf-8",
    )
    (billing_dir / "unrelated.py").write_text(
        "def helper():\n    return 42\n",
        encoding="utf-8",
    )
    (billing_dir / "test_jobs.py").write_text(
        "from django.tasks import task\n",
        encoding="utf-8",
    )

    apps_list = [
        SimpleNamespace(name="core_app", label="core_app", path=str(core_dir)),
        SimpleNamespace(name="billing_app", label="billing_app", path=str(billing_dir)),
    ]
    candidates = _find_candidate_modules_via_ast(
        apps_list,
        seed_task_classes={("django.tasks", "Task")},
        seed_task_factories={("django.tasks", "task")},
    )

    assert "core_app.base_tasks" in candidates
    assert "billing_app.jobs" in candidates
    assert "billing_app.custom_work" in candidates
    assert "billing_app.unrelated" not in candidates
    assert "billing_app.test_jobs" not in candidates


@pytest.mark.asyncio
async def test_list_tasks_discovers_subclasses_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeTask = _install_fake_django_tasks(monkeypatch, {})

    class CustomTask(FakeTask):
        def __init__(self, func: Any, retry_limit: int = 3) -> None:
            super().__init__(func=func, queue_name="custom", priority=5)
            self.retry_limit = retry_limit

    def send_email(user_id: int) -> None:
        """Send an email."""

    async def sync_data() -> None:
        """Sync async data."""

    task_a = FakeTask(func=send_email, queue_name="emails", priority=2)
    task_b = CustomTask(func=sync_data, retry_limit=5)

    # Simulate loaded app modules where task_a is imported in both tasks and views
    mod_tasks = ModuleType("blog.tasks")
    mod_tasks.send_email = task_a
    mod_views = ModuleType("blog.views")
    mod_views.send_email = task_a
    mod_views.sync_data = task_b

    send_email.__module__ = "blog.tasks"
    sync_data.__module__ = "blog.views"

    monkeypatch.setitem(sys.modules, "blog.tasks", mod_tasks)
    monkeypatch.setitem(sys.modules, "blog.views", mod_views)

    result = await list_tasks(app_labels=["blog"])
    assert result["total_count"] == 2
    by_name = {item["name"]: item for item in result["tasks"]}

    assert by_name["send_email"]["queue_name"] == "emails"
    assert by_name["send_email"]["is_async"] is False
    assert "user_id" in by_name["send_email"]["signature"]

    assert by_name["sync_data"]["is_async"] is True
    assert by_name["sync_data"]["task_class"].endswith("CustomTask")
    assert by_name["sync_data"]["extra_attributes"] == {"retry_limit": 5}
