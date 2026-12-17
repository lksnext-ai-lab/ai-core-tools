import errno
import os
import threading

import pytest

from utils.workspace_files import safe_local_name, unique_name, write_new_file


def test_no_overwrite_of_existing_file(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"old")
    assert write_new_file(str(tmp_path), "a.txt", b"new") == "a-2.txt"
    assert (tmp_path / "a.txt").read_bytes() == b"old"
    assert (tmp_path / "a-2.txt").read_bytes() == b"new"


def test_concurrent_writers_get_distinct_names(tmp_path):
    n = 20
    barrier = threading.Barrier(n)
    names, errors = [], []

    def work(i):
        try:
            barrier.wait(timeout=10)
            names.append(write_new_file(str(tmp_path), "f.bin", str(i).encode()))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert not errors
    assert len(set(names)) == n
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names)
    payloads = {str(i).encode() for i in range(n)}
    assert {(tmp_path / x).read_bytes() for x in names} == payloads


def test_symlink_at_destination_not_followed(tmp_path):
    target = tmp_path / "outside.txt"
    target.write_bytes(b"keep")
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(target, out / "a.txt")
    assert write_new_file(str(out), "a.txt", b"new") == "a-2.txt"
    assert target.read_bytes() == b"keep"
    assert os.path.islink(out / "a.txt")


def test_dangling_symlink_not_followed(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(tmp_path / "missing.txt", out / "a.txt")
    assert write_new_file(str(out), "a.txt", b"x") == "a-2.txt"
    assert not (tmp_path / "missing.txt").exists()


def test_temp_file_always_removed(tmp_path):
    write_new_file(str(tmp_path), "a.txt", b"x")
    assert [p.name for p in tmp_path.iterdir()] == ["a.txt"]


def test_temp_removed_and_oserror_after_max_attempts(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"1")
    (tmp_path / "a-2.txt").write_bytes(b"2")
    with pytest.raises(OSError):
        write_new_file(str(tmp_path), "a.txt", b"x", max_attempts=2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a-2.txt", "a.txt"]


def test_created_file_is_owner_only(tmp_path):
    write_new_file(str(tmp_path), "a.txt", b"x")
    assert (tmp_path / "a.txt").stat().st_mode & 0o077 == 0


def test_safe_local_name_cases():
    assert safe_local_name("../../etc/passwd") == "passwd"
    assert safe_local_name("..\\..\\x\\win.txt") == "win.txt"
    assert safe_local_name(".hidden") is None
    assert safe_local_name("bad\x00name") is None
    assert safe_local_name("bad\nname") is None
    assert safe_local_name("..") is None
    assert safe_local_name("") is None
    assert safe_local_name("a" * 201) is None


def test_unique_name():
    used = set()
    assert [unique_name("a.txt", used) for _ in range(3)] == ["a.txt", "a-2.txt", "a-3.txt"]


def test_multibyte_name_within_limit():
    name = "é" * 100  # 200 bytes
    assert safe_local_name(name) == name
    assert safe_local_name("é" * 101) is None


@pytest.mark.parametrize("bad", ["../x", "/abs/x", "a/b", ".hidden", "x\n", ""])
def test_unsafe_desired_name_rejected(tmp_path, bad):
    with pytest.raises(ValueError) as exc:
        write_new_file(str(tmp_path), bad, b"x")
    assert bad.strip() not in str(exc.value) or bad.strip() == ""
    assert list(tmp_path.iterdir()) == []


def test_temp_removed_when_write_fails(tmp_path, monkeypatch):
    real = os.fdopen

    class Boom:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, d):
            raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(os, "fdopen", lambda fd, mode: Boom(real(fd, mode)))
    with pytest.raises(OSError):
        write_new_file(str(tmp_path), "a.txt", b"x")
    assert list(tmp_path.iterdir()) == []


def test_fallback_when_hard_links_unsupported(tmp_path, monkeypatch):
    def no_link(*a, **k):
        raise OSError(errno.EPERM, "no links")

    monkeypatch.setattr(os, "link", no_link)
    (tmp_path / "a.txt").write_bytes(b"old")
    assert write_new_file(str(tmp_path), "a.txt", b"new") == "a-2.txt"
    assert (tmp_path / "a.txt").read_bytes() == b"old"
    assert (tmp_path / "a-2.txt").read_bytes() == b"new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a-2.txt", "a.txt"]


def test_other_link_error_propagates(tmp_path, monkeypatch):
    def bad_link(*a, **k):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(os, "link", bad_link)
    with pytest.raises(OSError):
        write_new_file(str(tmp_path), "a.txt", b"x")
    assert list(tmp_path.iterdir()) == []
