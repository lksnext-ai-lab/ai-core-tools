"""Guarded repository storage shared by the repository file tests (unit and integration).

SAFETY: these tests describe deletes and moves of paths such as ``/``. While one of the fixtures below is
active, every destructive call (``shutil.rmtree``/``move``, ``os.remove``/``unlink``/``rename``/``replace``/
``link``/``rmdir``, and what is built on them, such as ``pathlib``) may only act strictly inside the
repository under test or the test's scratch directory, both under its ``tmp_path``. Anything else is refused
without calling the real function, and fails the test at teardown even if the code swallowed the error. A
regression therefore fails the test instead of deleting real files. Keep every such test on a fixture.

Overwrites are refused the same way, through an audit hook: opening for writing (``open``, ``os.open``,
``Path.write_*``, ``shutil.copy*``) and ``os.truncate``, when the file is in the test's ``tmp_path`` outside
those two directories (the other repository included) or under the real ``REPO_BASE_FOLDER``. Writes anywhere
else are not looked at. To prepare files of the other repository in a test, use ``with repos.setting_up():``.

A thread started during the test that is still busy when it ends is reported, and stays refused.
Subprocesses and writes done inside C libraries (SQLite) are not covered.

Use (bind the fixture in the test module, pytest picks it up there)::

    from tests import _repository_storage as storage

    repos = storage.repos        # unit: repositories 1 and 2, no database
    db_repos = storage.db_repos  # integration: the same with real rows

Never keep a reference to one of the guarded functions taken at import time: it would bypass the guard.
"""

import functools
import io
import os
import queue
import shutil
import sys
import tempfile
import threading
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import pytest
from models.folder import Folder
from models.repository import Repository
from models.resource import Resource
from services import (
    folder_service,
    media_service,
    repository_import_service,
    repository_service,
    resource_service,
    silo_service,
)
from services.folder_service import FolderService
from tasks import media_tasks
from utils.path_safety import repository_entry_path

from tests.factories import AppFactory, SiloFactory, configure_factories

# Every module that defines REPO_BASE_FOLDER (the others import it from one of these when they need it).
REPOSITORY_BASE_MODULES = (
    resource_service,
    repository_service,
    media_service,
    silo_service,
    repository_import_service,
    media_tasks,
)

ONE_PATH_FUNCTIONS = ((os, "remove"), (os, "unlink"), (os, "rmdir"), (shutil, "rmtree"))
TWO_PATH_FUNCTIONS = ((os, "rename"), (os, "replace"), (os, "link"), (shutil, "move"))
_REMOVES_A_DIRECTORY = ("os.rmdir", "shutil.rmtree")
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
THREAD_GRACE_SECONDS = 2.0

_GUARDS = []  # the guards the audit hook applies; empty outside the tests that use one
_audit_hook_installed = False


def _audit(event, args):
    """Refuse writes to protected files. An audit hook cannot be removed: it does nothing without a guard."""
    if not _GUARDS or event not in ("open", "os.truncate"):
        return
    path = args[0]
    if isinstance(path, int) or (event == "open" and not (args[2] or 0) & _WRITE_FLAGS):
        return  # a descriptor was checked when it was opened; reading is not looked at
    operation = "open for writing" if event == "open" else event
    for guard in _GUARDS[:]:  # a copy: another thread may release one
        guard._check_write(operation, path, None)


def _install_audit_hook():
    global _audit_hook_installed
    if not _audit_hook_installed:
        sys.addaudithook(_audit)
        _audit_hook_installed = True


def _is_inside(path, root):
    return path.startswith(root.rstrip(os.sep) + os.sep)


def _is_idle_pool_worker(thread):
    """A ``ThreadPoolExecutor`` or AnyIO worker waiting for work. These outlive the call that started them."""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return True
    code = frame.f_code
    if code.co_name == "_worker" and code.co_filename.endswith(os.path.join("concurrent", "futures", "thread.py")):
        return True
    while frame is not None:
        if frame.f_code.co_name == "get" and frame.f_code.co_filename == queue.__file__:
            caller = frame.f_back
            return caller is not None and caller.f_code.co_name == "run" and "anyio" in caller.f_code.co_filename
        frame = frame.f_back
    return False


class OutsideStorageError(AssertionError):
    """A destructive call was refused."""


def _directory_of_fd(fd):
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        import fcntl  # macOS has no /proc

        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is None:
            raise
        return os.fsdecode(fcntl.fcntl(fd, getpath, bytes(1024)).rstrip(b"\0"))


def _locate(path, dir_fd):
    """``(entry, target)``: where the named entry is, and where it leads if it is a symlink."""
    path = os.fsdecode(os.fspath(path))
    if dir_fd is not None and not os.path.isabs(path):
        path = os.path.join(_directory_of_fd(dir_fd), path)
    path = path.rstrip("/") or "/"
    parent, name = os.path.split(path)
    target = os.path.realpath(path)
    if name in ("", ".", ".."):
        return target, target
    return os.path.join(os.path.realpath(parent or "."), name), target


class RepositoryStorage:
    """``base/<own_id>`` is the repository under test, ``base/<other_id>`` belongs to somebody else.

    Both start with ``keep.txt`` and ``docs/inner.txt``. Only ``own`` and ``scratch`` can be modified, so a test
    can compare ``snapshot(repos, repos.other, folders=True)`` or the whole ``snapshot(repos)``.
    """

    def __init__(self, sandbox: Path, own_id: int, other_id: int, patch: pytest.MonkeyPatch):
        self.own_id, self.other_id = own_id, other_id
        self.base = sandbox / "repositories"
        self.own = self.base / str(own_id)
        self.other = self.base / str(other_id)
        self.scratch = sandbox / "scratch"
        for directory, repository_id in ((self.own, own_id), (self.other, other_id)):
            (directory / "docs").mkdir(parents=True)
            (directory / "keep.txt").write_text(f"original {repository_id}")
            (directory / "docs" / "inner.txt").write_text(f"inner {repository_id}")
        self.scratch.mkdir()
        self.violations = []
        self.threads = []
        self.active = False
        self._patch = patch
        self._functions_patch = pytest.MonkeyPatch()
        self._quarantined = set()  # threads that outlived the test: still refused
        self._threads_before = set()
        self._sandbox = os.path.realpath(sandbox)
        self._real_bases = ()
        self._own_root = os.path.realpath(self.own)
        self._writable = (self._own_root, os.path.realpath(self.scratch))
        self._local = threading.local()

    # ----- guard -----

    def _is_allowed(self, operation, path):
        if any(path.startswith(root + os.sep) for root in self._writable):
            return True
        return (
            path == self._own_root
            and operation in _REMOVES_A_DIRECTORY
            and getattr(self._local, "deleting_repository", False)
        )

    def _applies(self):
        return self.active or threading.current_thread() in self._quarantined

    def write_is_refused(self, path, dir_fd=None):
        """Whether opening ``path`` for writing would be refused. It only decides, nothing is touched."""
        try:
            places = _locate(path, dir_fd)
        except Exception:  # noqa: BLE001
            return True
        protected = self._real_bases
        if not getattr(self._local, "setting_up", False):
            protected += (self._sandbox,)

        def within(place, roots):  # a root itself counts: ``tempfile`` opens its directory with O_TMPFILE
            return any(place == root or _is_inside(place, root) for root in roots)

        return any(not within(place, self._writable) and within(place, protected) for place in places)

    def _check_write(self, operation, path, dir_fd):
        if not self._applies() or getattr(self._local, "checked", False):
            return
        if self.write_is_refused(path, dir_fd):
            self.violations.append((operation, str(path)))
            raise OutsideStorageError(f"{operation} refused outside the test's storage: {path!r}")

    def _check(self, operation, path, dir_fd):
        if not self._applies():
            return
        try:
            allowed = all(self._is_allowed(operation, place) for place in _locate(path, dir_fd))
        except Exception:  # noqa: BLE001
            allowed = False  # a path that cannot be located is not proven safe
        if not allowed:
            self.violations.append((operation, str(path)))
            raise OutsideStorageError(f"{operation} refused outside the test's storage: {path!r}")

    def _one_path(self, operation, real):
        @functools.wraps(real)
        def call(path, *args, **kwargs):
            self._check(operation, path, kwargs.get("dir_fd"))
            return real(path, *args, **kwargs)

        return call

    def _two_paths(self, operation, real):
        @functools.wraps(real)
        def call(src, dst, *args, **kwargs):
            self._check(operation, src, kwargs.get("src_dir_fd"))
            self._check(operation, dst, kwargs.get("dst_dir_fd"))
            return real(src, dst, *args, **kwargs)

        return call

    def _os_open(self, real):
        """The audit event of ``os.open`` does not carry ``dir_fd``, so those calls are checked here."""

        @functools.wraps(real)
        def call(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is None or not flags & _WRITE_FLAGS:
                return real(path, flags, mode, dir_fd=dir_fd)
            self._check_write("os.open", path, dir_fd)
            self._local.checked = True  # the hook would resolve the path against the working directory
            try:
                return real(path, flags, mode, dir_fd=dir_fd)
            finally:
                self._local.checked = False

        return call

    def install(self):
        patch = self._patch
        real_bases = {os.environ.get("REPO_BASE_FOLDER"), *(m.REPO_BASE_FOLDER for m in REPOSITORY_BASE_MODULES)}
        self._real_bases = tuple(os.path.realpath(base) for base in real_bases if base)
        for guard in _GUARDS:  # left by a test whose thread was stuck, and has finished since
            if not guard.active:
                guard.release()
        # Idle pool workers are not ignored: work handed to them during the test must be noticed.
        self._threads_before = {t for t in threading.enumerate() if not _is_idle_pool_worker(t)}
        for module in REPOSITORY_BASE_MODULES:
            patch.setattr(module, "REPO_BASE_FOLDER", str(self.base))
        patch.setenv("REPO_BASE_FOLDER", str(self.base))  # some code reads the variable at call time
        patch.setattr(tempfile, "tempdir", str(self.scratch))
        # A log rollover renames files under logs/, which is not the test's business.
        patch.setattr(RotatingFileHandler, "shouldRollover", lambda *_args: False)
        self.active = True
        for wrap, functions in ((self._one_path, ONE_PATH_FUNCTIONS), (self._two_paths, TWO_PATH_FUNCTIONS)):
            for module, name in functions:
                wrapper = wrap(f"{module.__name__}.{name}", getattr(module, name))
                self._functions_patch.setattr(module, name, wrapper)
        self._functions_patch.setattr(os, "open", self._os_open(os.open))
        _install_audit_hook()
        _GUARDS.append(self)

    def _lingering_threads(self):
        """Threads that became busy during the test and still are after a short wait."""
        ignored = self._threads_before | set(self.threads) | {threading.current_thread()}
        pause = threading.Event()
        for _ in range(int(THREAD_GRACE_SECONDS / 0.01) + 1):
            busy = [t for t in threading.enumerate() if t not in ignored and not _is_idle_pool_worker(t)]
            if not busy:
                break
            pause.wait(0.01)
        return busy

    def release(self):
        """Put the real functions back, unless a thread that outlived the test is still running."""
        if any(thread.is_alive() and not _is_idle_pool_worker(thread) for thread in self._quarantined):
            return False
        self._quarantined = set()
        self._functions_patch.undo()
        if self in _GUARDS:
            _GUARDS.remove(self)
        return True

    # ----- what tests use -----

    @contextmanager
    def setting_up(self):
        """Let this thread write anywhere in the test's ``tmp_path``, to prepare files such as those of the
        other repository. Deletes and moves stay guarded, and so does the real ``REPO_BASE_FOLDER``.
        """
        previous = getattr(self._local, "setting_up", False)
        self._local.setting_up = True
        try:
            yield
        finally:
            self._local.setting_up = previous

    def allow_repository_delete(self):
        """Let ``repository_service`` (only) remove the directory of the repository under test."""
        guarded_rmtree = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            self._local.deleting_repository = True
            try:
                return guarded_rmtree(path, *args, **kwargs)
            finally:
                self._local.deleting_repository = False

        self._patch.setattr(repository_service, "shutil", SimpleNamespace(**{**vars(shutil), "rmtree": rmtree}))

    def run_in_threads(self, *calls, timeout=30):
        """Run the callables in parallel threads, released together. Return their results in order.

        All threads are joined before returning, then the first exception (if any) is raised.
        """
        barrier = threading.Barrier(len(calls))
        outcomes = [None] * len(calls)

        def run(index, function):
            try:
                barrier.wait(timeout)
                outcomes[index] = (True, function())
            except BaseException as exc:  # noqa: BLE001  re-raised in the test's thread
                outcomes[index] = (False, exc)

        threads = [threading.Thread(target=run, args=item, daemon=True) for item in enumerate(calls)]
        self.threads.extend(threads)
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout)
        if any(thread.is_alive() for thread in threads):
            raise AssertionError(f"threads still running after {timeout} s")
        for succeeded, value in outcomes:
            if not succeeded:
                raise value
        return [value for _, value in outcomes]


@contextmanager
def guarded_storage(sandbox, own_id=1, other_id=2, storage_class=RepositoryStorage):
    """The guard behind the fixtures. ``sandbox`` must be the test's ``tmp_path`` or a directory in it.

    Its own MonkeyPatch (not the ``monkeypatch`` fixture) restores the real functions as soon as this
    exits, before pytest removes ``tmp_path``.
    """
    patch = pytest.MonkeyPatch()
    storage = storage_class(Path(sandbox), own_id, other_id, patch)
    try:
        storage.install()
        yield storage
    finally:
        for thread in storage.threads:
            thread.join(10)
        survivors = [t for t in storage.threads if t.is_alive()] + storage._lingering_threads()
        storage._quarantined = set(survivors)
        storage.active = False  # a wrapper saved by another patcher becomes a plain pass-through
        patch.undo()
        storage.release()
        problems = []
        if survivors:
            names = [thread.name for thread in survivors]
            problems.append(f"threads still running, they stay refused: {names}")
        if storage.violations:
            problems.append(f"destructive calls outside the test's storage: {storage.violations}")
        assert not problems, "; ".join(problems)


@pytest.fixture
def repos(tmp_path):
    """Repositories 1 (used by the tests) and 2 (another app's), each with files. No database."""
    with guarded_storage(tmp_path) as storage:
        yield storage


# ----- integration variant -----


class DbRepositoryStorage(RepositoryStorage):
    """``repos`` backed by real rows: ``repository`` (of ``app``) and ``other_repository`` (of ``other_app``)."""

    db = None
    app = None
    other_app = None
    repository = None
    other_repository = None

    def add_folder(self, name, parent=None, repository=None):
        """Insert a folder row as it is, without the service's name validation."""
        folder = Folder(
            name=name,
            repository_id=(repository or self.repository).repository_id,
            parent_folder_id=parent.folder_id if parent else None,
        )
        self.db.add(folder)
        self.db.flush()
        return folder

    def add_resource(self, uri, folder=None, repository=None, content=None):
        """Insert a resource row as it is. ``content`` also writes its file (safe paths only)."""
        repository = repository or self.repository
        resource = Resource(
            name=os.path.splitext(os.path.basename(uri))[0],
            uri=uri,
            type=os.path.splitext(uri)[1],
            status="indexed",
            repository_id=repository.repository_id,
            folder_id=folder.folder_id if folder else None,
        )
        self.db.add(resource)
        self.db.flush()
        if content is not None:
            parts = [folder.get_path(), uri] if folder else [uri]
            path = Path(repository_entry_path(str(self.base / str(repository.repository_id)), *parts))
            path.parent.mkdir(parents=True, exist_ok=True)
            with self.setting_up():
                path.write_bytes(content)
        return resource


def _repository_row(db, app):
    silo = SiloFactory(app=app)
    repository = Repository(name="repo", app_id=app.app_id, silo_id=silo.silo_id, type="repo", status="active")
    db.add(repository)
    db.flush()
    return repository


@pytest.fixture
def db_repos(tmp_path, db, fake_app):
    """Guarded storage for two repositories that exist in the test database, in two different apps."""
    configure_factories(db)
    other_app = AppFactory()
    repository, other_repository = _repository_row(db, fake_app), _repository_row(db, other_app)
    with guarded_storage(
        tmp_path, repository.repository_id, other_repository.repository_id, DbRepositoryStorage
    ) as storage:
        storage.db = db
        storage.app, storage.other_app = fake_app, other_app
        storage.repository, storage.other_repository = repository, other_repository
        yield storage


# ----- helpers -----


def snapshot(repos, directory=None, *, folders=False):
    """Content of every file and symlink under ``directory`` (default: all repositories), by relative path.

    ``folders=True`` also records directories (as ``None``), so an added or removed empty one shows up.
    """
    root = directory or repos.base

    def describe(path):
        if path.is_symlink():
            return f"-> {os.readlink(path)}"
        return path.read_bytes() if path.is_file() else None

    return {
        path.relative_to(root).as_posix(): describe(path)
        for path in root.rglob("*")
        if folders or path.is_symlink() or not path.is_dir()
    }


def upload(name, content=b"evil"):
    return SimpleNamespace(filename=name, file=io.BytesIO(content))


def stored_folder(mocker, path, folder_id=7):
    """Mock a folder row of repository 1 whose stored path is ``path`` (no database)."""
    folder = SimpleNamespace(folder_id=folder_id, name=path, repository_id=1, parent_folder_id=None, status="active")
    mocker.patch.object(folder_service.FolderRepository, "get_by_id", return_value=folder)
    mocker.patch.object(FolderService, "get_folder_path", return_value=path)
    return folder
