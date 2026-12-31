"""The guard of ``tests/_repository_storage.py`` must refuse, and report, everything outside its storage.

SAFETY: the only "outside" these cases ever touch is ``tmp_path / "victim"``, a sibling of the guarded
sandbox. If the guard were broken, nothing but the test's own temp directory could be damaged.
"""

import ast
import os
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

import anyio
import pytest
from anyio.from_thread import start_blocking_portal
from services import repository_service, resource_service

from tests import _repository_storage as storage_module
from tests._repository_storage import (
    ONE_PATH_FUNCTIONS,
    REPOSITORY_BASE_MODULES,
    TWO_PATH_FUNCTIONS,
    OutsideStorageError,
    guarded_storage,
    snapshot,
)

GUARDED = ONE_PATH_FUNCTIONS + TWO_PATH_FUNCTIONS
BACKEND = Path(__file__).resolve().parents[3] / "backend"
REPORTED = "destructive calls outside the test's storage"


@pytest.fixture
def victim(tmp_path):
    """Something that must survive: a file, an empty folder and a full folder outside the sandbox."""
    path = tmp_path / "victim"
    (path / "empty").mkdir(parents=True)
    (path / "full").mkdir()
    (path / "full" / "inner.txt").write_text("victim inner")
    (path / "file.txt").write_text("victim")
    return path


@pytest.fixture
def sandbox(tmp_path):
    path = tmp_path / "sandbox"
    path.mkdir()
    return path


@pytest.fixture
def guarded(sandbox):
    """A guard whose violations the test expects; they are read and cleared before it exits."""
    with guarded_storage(sandbox) as storage:
        yield storage
        storage.violations.clear()


def state(directory):
    return snapshot(None, directory, folders=True)


# (function, call) pairs: ``call(own, outside)`` puts the outside path in every position of every function.
OUTSIDE_CALLS = {
    "os.remove": lambda own, out: os.remove(out / "file.txt"),
    "os.unlink": lambda own, out: os.unlink(out / "file.txt"),
    "os.rmdir": lambda own, out: os.rmdir(out / "empty"),
    "shutil.rmtree": lambda own, out: shutil.rmtree(out / "full"),
    "shutil.rmtree ignore_errors": lambda own, out: shutil.rmtree(out / "full", ignore_errors=True),
    "os.rename source": lambda own, out: os.rename(out / "file.txt", own / "new.txt"),
    "os.rename destination": lambda own, out: os.rename(own / "keep.txt", out / "file.txt"),
    "os.rename keywords": lambda own, out: os.rename(src=own / "keep.txt", dst=out / "file.txt"),
    "os.replace source": lambda own, out: os.replace(out / "file.txt", own / "new.txt"),
    "os.replace destination": lambda own, out: os.replace(own / "keep.txt", out / "file.txt"),
    "os.link source": lambda own, out: os.link(out / "file.txt", own / "new.txt"),
    "os.link destination": lambda own, out: os.link(own / "keep.txt", out / "new.txt"),
    "shutil.move source": lambda own, out: shutil.move(out / "file.txt", own / "new.txt"),
    "shutil.move destination": lambda own, out: shutil.move(own / "keep.txt", out / "file.txt"),
    "os.removedirs": lambda own, out: os.removedirs(out / "empty"),
    "os.renames": lambda own, out: os.renames(out / "file.txt", own / "new.txt"),
    "Path.unlink": lambda own, out: (out / "file.txt").unlink(),
    "Path.rmdir": lambda own, out: (out / "empty").rmdir(),
    "Path.rename": lambda own, out: (own / "keep.txt").rename(out / "file.txt"),
    "Path.replace": lambda own, out: (own / "keep.txt").replace(out / "file.txt"),
    "Path.hardlink_to": lambda own, out: (own / "new.txt").hardlink_to(out / "file.txt"),
}


class TestRefusesOutside:
    @pytest.mark.parametrize("call", OUTSIDE_CALLS.values(), ids=OUTSIDE_CALLS.keys())
    def test_every_function_and_path(self, guarded, victim, call):
        before = state(victim), state(guarded.base)

        with pytest.raises(OutsideStorageError):
            call(guarded.own, victim)

        assert (state(victim), state(guarded.base)) == before
        assert len(guarded.violations) == 1

    @pytest.mark.parametrize("call", OUTSIDE_CALLS.values(), ids=OUTSIDE_CALLS.keys())
    def test_the_other_repository_is_outside_too(self, guarded, call):
        for extra in ("empty", "full"):
            (guarded.other / extra).mkdir()
        with guarded.setting_up():
            (guarded.other / "file.txt").write_text("other")
        before = state(guarded.base)

        with pytest.raises(OutsideStorageError):
            call(guarded.own, guarded.other)

        assert state(guarded.base) == before

    @pytest.mark.parametrize(
        "call",
        [
            lambda own: os.remove("file.txt"),
            lambda own: os.unlink(b"file.txt"),
            lambda own: os.rmdir("empty"),
            lambda own: shutil.rmtree("full"),
            lambda own: os.rename("file.txt", own / "new.txt"),
            lambda own: os.replace(own / "keep.txt", "file.txt"),
        ],
    )
    def test_relative_paths_are_resolved_against_the_working_directory(
        self, guarded, victim, monkeypatch, call
    ):
        monkeypatch.chdir(victim)
        before = state(victim)

        with pytest.raises(OutsideStorageError):
            call(guarded.own)

        assert state(victim) == before

    @pytest.mark.parametrize(
        "directory, call",
        [
            (".", lambda own, fd: os.unlink("file.txt", dir_fd=fd)),
            (".", lambda own, fd: os.remove("file.txt", dir_fd=fd)),
            (".", lambda own, fd: os.rmdir("empty", dir_fd=fd)),
            (".", lambda own, fd: os.rename("file.txt", own / "new.txt", src_dir_fd=fd)),
            (".", lambda own, fd: os.replace(own / "keep.txt", "file.txt", dst_dir_fd=fd)),
            (".", lambda own, fd: os.link("file.txt", own / "new.txt", src_dir_fd=fd)),
            ("full", lambda own, fd: os.unlink("../file.txt", dir_fd=fd)),
        ],
    )
    def test_paths_relative_to_a_directory_descriptor(self, guarded, victim, directory, call):
        fd = os.open(victim / directory, os.O_RDONLY)
        before = state(victim)
        try:
            with pytest.raises(OutsideStorageError):
                call(guarded.own, fd)
        finally:
            os.close(fd)

        assert state(victim) == before

    def test_a_symlink_inside_that_leads_outside(self, guarded, victim):
        (guarded.own / "link").symlink_to(victim)
        before = state(victim)

        for call in (
            lambda: os.remove(guarded.own / "link" / "file.txt"),
            lambda: shutil.rmtree(guarded.own / "link" / "full"),
            lambda: os.remove(guarded.own / "link"),
            lambda: os.rename(guarded.own / "keep.txt", guarded.own / "link" / "new.txt"),
            lambda: shutil.move(guarded.own / "keep.txt", guarded.own / "link"),
        ):
            with pytest.raises(OutsideStorageError):
                call()

        assert state(victim) == before

    def test_a_symlink_outside_that_leads_inside(self, guarded, victim):
        link = victim / "link"
        link.symlink_to(guarded.own / "keep.txt")

        for call in (lambda: os.remove(link), lambda: os.rename(link, guarded.own / "new.txt")):
            with pytest.raises(OutsideStorageError):
                call()

        assert link.is_symlink()

    def test_dot_dot_after_a_symlink_is_followed_like_the_filesystem_does(self, guarded, victim):
        (guarded.own / "link").symlink_to(victim / "full")
        before = state(victim)

        with pytest.raises(OutsideStorageError):
            os.remove(f"{guarded.own}/link/../file.txt")

        assert state(victim) == before

    @pytest.mark.parametrize("path", ["", "docs/..", "."])
    def test_the_repository_directory_itself(self, guarded, path):
        target = f"{guarded.own}/{path}" if path else str(guarded.own)
        before = state(guarded.base)

        for call in (shutil.rmtree, os.rmdir):
            with pytest.raises(OutsideStorageError):
                call(target)

        assert state(guarded.base) == before


class TestAllowsInside:
    def test_every_function_on_the_repository_under_test(self, guarded):
        own = guarded.own
        os.link(own / "keep.txt", own / "linked.txt")
        os.rename(own / "linked.txt", own / "renamed.txt")
        os.replace(own / "renamed.txt", own / "replaced.txt")
        shutil.move(own / "replaced.txt", own / "docs")
        os.remove(own / "docs" / "replaced.txt")
        os.unlink(own / "docs" / "inner.txt")
        os.rmdir(own / "docs")
        (own / "a" / "b" / "c").mkdir(parents=True)
        (own / "a" / "b" / "c" / "f").write_text("x")
        shutil.rmtree(own / "a")  # uses os.unlink and os.rmdir with dir_fd

        assert state(own) == {"keep.txt": b"original 1"}
        assert guarded.violations == []

    def test_relative_paths_inside(self, guarded, monkeypatch):
        monkeypatch.chdir(guarded.own)

        os.remove("keep.txt")
        shutil.rmtree("docs")

        assert state(guarded.own) == {}

    def test_temporary_files_are_created_in_the_scratch_directory(self, guarded):
        with tempfile.NamedTemporaryFile() as named:
            assert Path(named.name).parent == guarded.scratch
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "f").write_text("x")

        assert guarded.violations == []

    def test_repository_service_may_delete_the_repository_under_test(self, guarded):
        guarded.allow_repository_delete()

        repository_service.shutil.rmtree(str(guarded.own))

        assert not guarded.own.exists()
        assert guarded.violations == []

    def test_that_permission_covers_nothing_else(self, guarded, victim):
        guarded.allow_repository_delete()
        before = state(victim), state(guarded.base)

        for call in (
            lambda: repository_service.shutil.rmtree(str(guarded.other)),
            lambda: repository_service.shutil.rmtree(str(guarded.base)),
            lambda: repository_service.shutil.rmtree(str(victim)),
            lambda: shutil.rmtree(str(guarded.own)),  # every other module
            lambda: os.rmdir(guarded.own),
        ):
            with pytest.raises(OutsideStorageError):
                call()

        assert (state(victim), state(guarded.base)) == before


class TestThreads:
    def test_results_come_back_in_order(self, guarded):
        names = ("keep.txt", "docs/inner.txt")

        results = guarded.run_in_threads(*[lambda n=n: os.remove(guarded.own / n) or n for n in names])

        assert results == list(names)
        assert snapshot(guarded, guarded.own) == {}

    def test_a_thread_is_guarded_and_its_error_reaches_the_test(self, guarded, victim):
        before = state(victim)

        with pytest.raises(OutsideStorageError):
            guarded.run_in_threads(lambda: os.remove(victim / "file.txt"), lambda: None)

        assert state(victim) == before
        assert len(guarded.violations) == 1

    def test_the_delete_permission_is_not_shared_between_threads(self, guarded, monkeypatch):
        guarded.allow_repository_delete()
        real_scandir = os.scandir
        refused = []

        def scandir_then_try_from_another_thread(path):
            # Runs inside repository_service's rmtree, while this thread holds the permission.
            if not refused:
                refused.append(True)
                with pytest.raises(OutsideStorageError):
                    guarded.run_in_threads(lambda: shutil.rmtree(guarded.own))
                assert guarded.own.exists()
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", scandir_then_try_from_another_thread)

        repository_service.shutil.rmtree(str(guarded.own))

        assert refused == [True]
        assert [operation for operation, _ in guarded.violations] == ["shutil.rmtree"]
        assert not guarded.own.exists()


class TestReportingAndRestoring:
    def test_a_swallowed_refusal_still_fails_at_exit(self, sandbox, victim):
        # suppress() stands for a service that swallows the error.
        with pytest.raises(AssertionError, match=REPORTED), guarded_storage(sandbox), suppress(Exception):
            os.remove(victim / "file.txt")

        assert (victim / "file.txt").read_text() == "victim"

    def test_real_functions_are_back_after_exit_even_when_the_test_fails(self, sandbox):
        def current():
            return (
                [getattr(module, name) for module, name in GUARDED],
                [module.REPO_BASE_FOLDER for module in REPOSITORY_BASE_MODULES],
                os.environ.get("REPO_BASE_FOLDER"),
                tempfile.tempdir,
                RotatingFileHandler.shouldRollover,
            )

        before = current()

        with pytest.raises(RuntimeError, match="test failed"), guarded_storage(sandbox) as storage:
            assert all(getattr(m, n) is not real for (m, n), real in zip(GUARDED, before[0]))
            assert {m.REPO_BASE_FOLDER for m in REPOSITORY_BASE_MODULES} == {str(storage.base)}
            assert os.environ["REPO_BASE_FOLDER"] == str(storage.base)
            raise RuntimeError("test failed")

        assert current() == before

    def test_a_guarded_function_kept_after_exit_passes_through(self, sandbox, victim):
        with guarded_storage(sandbox):
            kept = os.remove

        kept(victim / "file.txt")

        assert not (victim / "file.txt").exists()


def _open(path, mode):
    with open(path, mode) as handle:
        if handle.writable():
            handle.write(b"evil" if "b" in mode else "evil")


def _os_open(path, flags, **kwargs):
    os.close(os.open(path, flags, **kwargs))


WRITES = {
    "open w": lambda own, out: _open(out / "file.txt", "w"),
    "open wb": lambda own, out: _open(out / "file.txt", "wb"),
    "open a": lambda own, out: _open(out / "file.txt", "a"),
    "open r+": lambda own, out: _open(out / "file.txt", "r+"),
    "open x, new file": lambda own, out: _open(out / "new.txt", "x"),
    "open, bytes path": lambda own, out: _open(os.fsencode(out / "file.txt"), "w"),
    "Path.write_text": lambda own, out: (out / "file.txt").write_text("evil"),
    "Path.write_bytes": lambda own, out: (out / "new.txt").write_bytes(b"evil"),
    "Path.touch": lambda own, out: (out / "new.txt").touch(),
    "os.open O_TRUNC": lambda own, out: _os_open(out / "file.txt", os.O_WRONLY | os.O_TRUNC),
    "os.open O_CREAT": lambda own, out: _os_open(out / "new.txt", os.O_RDONLY | os.O_CREAT),
    "os.truncate": lambda own, out: os.truncate(out / "file.txt", 0),
    "shutil.copy": lambda own, out: shutil.copy(own / "keep.txt", out / "file.txt"),
    "shutil.copy2 into a folder": lambda own, out: shutil.copy2(own / "keep.txt", out / "empty"),
    "shutil.copyfile": lambda own, out: shutil.copyfile(own / "keep.txt", out / "new.txt"),
}


@pytest.fixture
def storage_around_victim(tmp_path, victim):
    """Like ``repos``, with the victim inside ``tmp_path``: there it is protected from writes too."""
    with guarded_storage(tmp_path) as storage:
        yield storage
        storage.violations.clear()


class TestRefusesOverwrites:
    @pytest.mark.parametrize("call", WRITES.values(), ids=WRITES.keys())
    def test_in_tmp_path_outside_the_repository_under_test(self, storage_around_victim, victim, call):
        before = state(victim)

        with pytest.raises(OutsideStorageError):
            call(storage_around_victim.own, victim)

        assert state(victim) == before
        assert len(storage_around_victim.violations) == 1

    @pytest.mark.parametrize("call", WRITES.values(), ids=WRITES.keys())
    def test_in_the_other_repository(self, repos_like, call):
        (repos_like.other / "empty").mkdir()
        with repos_like.setting_up():
            (repos_like.other / "file.txt").write_text("other")
        before = state(repos_like.other)

        with pytest.raises(OutsideStorageError):
            call(repos_like.own, repos_like.other)

        assert state(repos_like.other) == before

    def test_escaped_relative_and_symlinked_paths(self, storage_around_victim, victim, monkeypatch):
        own = storage_around_victim.own
        (own / "link").symlink_to(victim)
        before = state(victim)
        monkeypatch.chdir(victim)

        for target in (own / "link" / "file.txt", f"{own}/../../victim/file.txt", "file.txt"):
            with pytest.raises(OutsideStorageError):
                _open(target, "w")

        assert state(victim) == before

    def test_relative_to_a_directory_descriptor(self, storage_around_victim, victim):
        fd = os.open(victim, os.O_RDONLY)
        before = state(victim)
        try:
            with pytest.raises(OutsideStorageError):
                _os_open("file.txt", os.O_WRONLY | os.O_TRUNC, dir_fd=fd)
        finally:
            os.close(fd)

        assert state(victim) == before

    def test_reading_and_writing_where_it_belongs_still_work(self, storage_around_victim, victim):
        own, scratch = storage_around_victim.own, storage_around_victim.scratch
        fd = os.open(own, os.O_RDONLY)
        try:
            _os_open("by_fd.txt", os.O_WRONLY | os.O_CREAT, dir_fd=fd)
        finally:
            os.close(fd)

        assert (victim / "file.txt").read_text() == "victim"
        shutil.copy(victim / "file.txt", own / "copy.txt")
        (scratch / "f").write_text("x")

        assert (own / "copy.txt").read_text() == "victim"
        assert storage_around_victim.violations == []

    def test_setting_up_allows_the_other_repository_only_for_writes(self, repos_like):
        with repos_like.setting_up():
            (repos_like.other / "seeded.txt").write_text("seeded")
            with pytest.raises(OutsideStorageError):
                os.remove(repos_like.other / "seeded.txt")

        with pytest.raises(OutsideStorageError):
            (repos_like.other / "seeded.txt").write_text("again")
        assert (repos_like.other / "seeded.txt").read_text() == "seeded"

    def test_setting_up_can_be_nested(self, repos_like):
        with repos_like.setting_up():
            with repos_like.setting_up():
                pass
            (repos_like.other / "new.txt").write_text("x")

        assert repos_like.violations == []

    def test_the_real_repository_folder_is_protected(self, sandbox, monkeypatch):
        """Only the decision is asked for: nothing is written outside ``tmp_path``."""
        from_module = Path(resource_service.REPO_BASE_FOLDER)
        from_environment = sandbox.parent / "configured"
        monkeypatch.setenv("REPO_BASE_FOLDER", str(from_environment))

        with guarded_storage(sandbox) as storage:
            for base in (from_module, from_environment):
                assert storage.write_is_refused(base / "1" / "file.txt")
                with storage.setting_up():
                    assert storage.write_is_refused(base / "1" / "file.txt")
            assert not storage.write_is_refused(BACKEND.parent / "logs" / "app.log")
            assert not storage.write_is_refused(storage.own / "file.txt")

    def test_a_swallowed_write_is_reported_at_exit(self, sandbox):
        with pytest.raises(AssertionError, match=REPORTED), guarded_storage(sandbox) as storage, suppress(Exception):
            (storage.other / "keep.txt").write_text("evil")

        assert (sandbox / "repositories" / "2" / "keep.txt").read_text() == "original 2"

    def test_nothing_is_refused_after_exit(self, sandbox):
        with guarded_storage(sandbox):
            pass

        (sandbox / "repositories" / "2" / "keep.txt").write_text("free")
        (sandbox / "new.txt").write_text("free")


class TestThreadsThatOutliveTheTest:
    @pytest.fixture(autouse=True)
    def short_grace(self, monkeypatch):
        monkeypatch.setattr(storage_module, "THREAD_GRACE_SECONDS", 0.2)

    def test_is_reported_and_stays_refused(self, sandbox, victim):
        release, errors = threading.Event(), []

        def late_delete():
            release.wait(30)
            try:
                os.remove(victim / "file.txt")
            except OutsideStorageError as exc:
                errors.append(exc)

        thread = threading.Thread(target=late_delete, name="late", daemon=True)
        try:
            with pytest.raises(AssertionError, match="threads still running.*late"), guarded_storage(sandbox) as storage:
                thread.start()

            assert not storage.release()  # not while it runs
            os.rename(victim / "full" / "inner.txt", victim / "moved.txt")  # everybody else is free
        finally:
            release.set()
            thread.join(10)

        assert len(errors) == 1
        assert (victim / "file.txt").read_text() == "victim"
        assert storage.release()

    def test_is_reported_together_with_the_violations(self, sandbox, victim):
        release = threading.Event()
        thread = threading.Thread(target=release.wait, args=(30,), name="late", daemon=True)
        try:
            with pytest.raises(AssertionError) as exc, guarded_storage(sandbox) as storage:
                thread.start()
                with suppress(Exception):
                    os.remove(victim / "file.txt")
        finally:
            release.set()
            thread.join(10)
        storage.release()

        assert "threads still running" in str(exc.value)
        assert REPORTED in str(exc.value)

    def test_a_busy_pool_worker_is_reported(self, sandbox):
        release = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                with pytest.raises(AssertionError, match="threads still running"), guarded_storage(sandbox) as storage:
                    executor.submit(release.wait, 30)
            finally:
                release.set()
        storage.release()

    def test_a_pool_worker_from_before_the_test_is_reported_and_then_released(self, sandbox, victim, tmp_path):
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            release.wait(30)

        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(lambda: None).result()  # the worker exists, idle, before the guard
            try:
                with pytest.raises(AssertionError, match="threads still running"), guarded_storage(sandbox):
                    executor.submit(work)
                    assert started.wait(10)
            finally:
                release.set()
            executor.submit(lambda: None).result()
            for _ in range(200):  # the worker goes back to waiting just after its result is delivered
                if storage_module._is_idle_pool_worker(next(iter(executor._threads))):
                    break
                threading.Event().wait(0.01)

            (tmp_path / "next").mkdir()
            with guarded_storage(tmp_path / "next"):
                pass

            executor.submit(os.remove, victim / "file.txt").result()  # no longer refused
        assert not (victim / "file.txt").exists()

    def test_idle_pool_workers_and_finishing_threads_are_not(self, sandbox):
        executor = ThreadPoolExecutor(max_workers=2)
        with start_blocking_portal() as portal, guarded_storage(sandbox):
            executor.submit(lambda: None).result()
            portal.call(anyio.to_thread.run_sync, lambda: None)
            threading.Thread(target=threading.Event().wait, args=(0.05,)).start()
        executor.shutdown()


@pytest.fixture
def repos_like(tmp_path):
    with guarded_storage(tmp_path) as storage:
        yield storage
        storage.violations.clear()


# ----- the backend cannot get around the guard -----

GUARDED_NAMES = {
    "os": {name for module, name in GUARDED if module is os} | {"removedirs", "renames"},
    "shutil": {name for module, name in GUARDED if module is shutil},
}
GUARDED_NAMES["posix"] = GUARDED_NAMES["os"]
LISTED_MODULES = {module.__name__ for module in REPOSITORY_BASE_MODULES}


def _import_time_nodes(node):
    """Nodes evaluated when the module is imported: everything but the bodies of functions."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            defaults = [d for d in (*child.args.defaults, *child.args.kw_defaults) if d is not None]
            for part in (*getattr(child, "decorator_list", []), *defaults):
                yield part
                yield from _import_time_nodes(part)
        else:
            yield child
            yield from _import_time_nodes(child)


def _is_repository_base(node):
    """A use of the name, or of the string as an argument or key (``os.getenv``, ``os.environ[...]``)."""
    name = "REPO_BASE_FOLDER"
    if isinstance(node, ast.Name):
        return node.id == name
    if isinstance(node, ast.Attribute):
        return node.attr == name
    if isinstance(node, ast.alias):
        return node.name == name
    if isinstance(node, ast.Call):
        values = [*node.args, *(keyword.value for keyword in node.keywords)]
    elif isinstance(node, ast.Subscript):
        values = [node.slice]
    else:
        return False
    return any(isinstance(value, ast.Constant) and value.value == name for value in values)


def _problems(source, module="services.example"):
    tree = ast.parse(source)
    problems, aliases, called = [], {}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in GUARDED_NAMES:
                    aliases[alias.asname or root] = root
        elif isinstance(node, ast.ImportFrom) and node.module in GUARDED_NAMES and node.level == 0:
            for alias in node.names:
                if alias.name == "*" or alias.name in GUARDED_NAMES[node.module]:
                    problems.append(f"imports {node.module}.{alias.name}")
        elif isinstance(node, ast.Call):
            called.add(node.func)
    import_time = set(_import_time_nodes(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node not in called:
            root = aliases.get(node.value.id)
            if root and node.attr in GUARDED_NAMES[root]:
                when = "at import time" if node in import_time else "without calling it"
                problems.append(f"refers to {root}.{node.attr} {when}")
    if module not in LISTED_MODULES and any(map(_is_repository_base, import_time)):
        problems.append("reads or binds REPO_BASE_FOLDER at import time")
    return problems


def _backend_sources():
    for path in BACKEND.rglob("*.py"):
        yield path.relative_to(BACKEND).with_suffix("").as_posix().replace("/", "."), path.read_text("utf-8")


class TestCoverageOfTheBackend:
    def test_nothing_in_the_backend_gets_around_the_guard(self):
        found = {(module, problem) for module, source in _backend_sources() for problem in _problems(source, module)}

        assert found == set()

    def test_every_listed_module_defines_the_repository_folder(self):
        defining = {
            module
            for module, source in _backend_sources()
            if any(
                isinstance(node, ast.Name) and node.id == "REPO_BASE_FOLDER" and isinstance(node.ctx, ast.Store)
                for node in _import_time_nodes(ast.parse(source))
            )
        }

        assert defining == LISTED_MODULES

    @pytest.mark.parametrize(
        "source",
        [
            "from os import remove",
            "from os import (\n    path,\n    replace as swap,\n)",
            "from shutil import rmtree",
            "from shutil import *",
            "def f():\n    from posix import unlink",
            "import os\nDELETE = os.remove",
            "import os as system\ndef f(paths):\n    return list(map(system.unlink, paths))",
            "import shutil\ndef f(move=shutil.move):\n    move('a', 'b')",
            "import asyncio, os\nasync def f(p):\n    await asyncio.to_thread(os.rmdir, p)",
            "from services.resource_service import REPO_BASE_FOLDER",
            "from services.resource_service import (\n    ResourceService,\n    REPO_BASE_FOLDER as BASE,\n)",
            "import os\nREPO_BASE_FOLDER = '/data'",
            "import os\nBASE = os.path.abspath(\n    os.getenv(\n        'REPO_BASE_FOLDER'\n    )\n)",
            "import os\nclass C:\n    BASE = os.environ['REPO_BASE_FOLDER']",
            "import os\nBASE = os.environ.get('REPO_BASE_FOLDER', 'data')",
            "from services import resource_service\nBASE = resource_service.REPO_BASE_FOLDER",
            "import os\ndef f(base=os.getenv('REPO_BASE_FOLDER')):\n    pass",
        ],
    )
    def test_the_check_catches(self, source):
        assert _problems(source)

    @pytest.mark.parametrize(
        "source",
        [
            "import os\ndef f(p):\n    os.remove(p)",
            "from os import path",
            "def f(text):\n    return text.replace('a', 'b')",
            "def f():\n    from services.resource_service import REPO_BASE_FOLDER\n    return REPO_BASE_FOLDER",
            "import os\ndef f():\n    return os.getenv('REPO_BASE_FOLDER')",
            "DEFAULTS = {'REPO_BASE_FOLDER': 'data/repositories'}",
        ],
    )
    def test_the_check_accepts(self, source):
        assert _problems(source) == []
