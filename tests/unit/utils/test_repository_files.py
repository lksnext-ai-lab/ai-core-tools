"""Placing files in repository storage never overwrites (utils/repository_files.py).

These helpers delete and move files, so every case runs on the guarded ``repos`` fixture and works inside the
repository under test.
"""

import errno
import os

import pytest
from utils.repository_files import (
    MAX_NAME_BYTES,
    free_name,
    move_new_file,
    place_new_file,
)

from tests import _repository_storage as storage
from tests._repository_storage import snapshot

repos = storage.repos  # the guarded fixture


def writing(content):
    return lambda output: output.write(content)


def fail_link(code):
    def link(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    return link


def temporary_files(directory):
    return [entry.name for entry in directory.iterdir() if entry.name.endswith(".tmp")]


def test_a_taken_name_gets_a_suffix(repos):
    names = [place_new_file(str(repos.own), "keep.txt", writing(f"new {n}".encode())) for n in (2, 3)]

    assert names == ["keep-2.txt", "keep-3.txt"]
    assert (repos.own / "keep.txt").read_text() == "original 1"
    assert (repos.own / "keep-2.txt").read_bytes() == b"new 2"
    assert (repos.own / "keep-3.txt").read_bytes() == b"new 3"
    assert temporary_files(repos.own) == []


def test_names_held_by_rows_are_skipped(repos):
    name = place_new_file(str(repos.own), "lost.pdf", writing(b"x"), is_taken={"lost.pdf", "lost-2.pdf"}.__contains__)

    assert name == "lost-3.pdf"


def test_a_directory_or_dangling_symlink_is_not_replaced(repos):
    (repos.own / "a.txt").symlink_to(repos.own / "nowhere")

    assert place_new_file(str(repos.own), "docs", writing(b"x")) == "docs-2"
    assert place_new_file(str(repos.own), "a.txt", writing(b"x")) == "a-2.txt"
    assert (repos.own / "a.txt").is_symlink()


@pytest.mark.parametrize("stem", ["x" * 400, "ñ" * 200])
def test_long_names_are_shortened_keeping_the_extension(repos, stem):
    first, second = (place_new_file(str(repos.own), f"{stem}.pdf", writing(b"x")) for _ in range(2))

    for name in (first, second):
        assert len(name.encode()) <= MAX_NAME_BYTES
        assert name.endswith(".pdf")
    assert second.endswith("-2.pdf")


def test_more_than_a_hundred_collisions(repos):
    names = [place_new_file(str(repos.own), "n.txt", writing(b"x")) for _ in range(130)]

    assert names[-1] == "n-130.txt"


def test_new_files_get_the_same_permissions_as_with_open(repos):
    (repos.own / "reference").write_bytes(b"")

    name = place_new_file(str(repos.own), "new.txt", writing(b"x"))

    assert (repos.own / name).stat().st_mode == (repos.own / "reference").stat().st_mode


def test_a_failed_write_leaves_nothing(repos):
    before = snapshot(repos, folders=True)

    def write(output):
        output.write(b"half")
        raise RuntimeError("client gone")

    with pytest.raises(RuntimeError):
        place_new_file(str(repos.own), "new.txt", write)

    assert snapshot(repos, folders=True) == before


@pytest.mark.parametrize("code", [errno.EPERM, errno.EOPNOTSUPP])
def test_without_hard_links_nothing_is_overwritten(repos, code):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "link", fail_link(code))
        placed = place_new_file(str(repos.own), "keep.txt", writing(b"new"))
        copied = move_new_file(str(repos.own / "keep.txt"), str(repos.own / "docs"), "inner.txt", keep_source=True)
        moved = move_new_file(str(repos.own / placed), str(repos.own / "docs"), "inner.txt")

    assert (placed, copied, moved) == ("keep-2.txt", "inner-2.txt", "inner-3.txt")
    assert (repos.own / "keep.txt").read_text() == "original 1"
    assert (repos.own / "docs" / "inner.txt").read_text() == "inner 1"
    assert (repos.own / "docs" / "inner-2.txt").read_text() == "original 1"
    assert (repos.own / "docs" / "inner-3.txt").read_bytes() == b"new"
    assert not (repos.own / "keep-2.txt").exists()
    assert temporary_files(repos.own) == temporary_files(repos.own / "docs") == []


def test_across_filesystems_the_file_is_copied(repos):
    real_link = os.link

    def link(source, destination, **kwargs):
        if os.path.basename(source) == "keep.txt":
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        return real_link(source, destination, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "link", link)
        name = move_new_file(str(repos.own / "keep.txt"), str(repos.own / "docs"), "inner.txt")

    assert name == "inner-2.txt"
    assert (repos.own / "docs" / "inner-2.txt").read_text() == "original 1"
    assert not (repos.own / "keep.txt").exists()


def test_other_link_errors_are_raised(repos):
    before = snapshot(repos, folders=True)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "link", fail_link(errno.EIO))
        with pytest.raises(OSError, match=os.strerror(errno.EIO)):
            move_new_file(str(repos.own / "keep.txt"), str(repos.own / "docs"), "keep.txt")

    assert snapshot(repos, folders=True) == before


def test_move_keeps_both_files_on_a_collision(repos):
    name = move_new_file(str(repos.own / "keep.txt"), str(repos.own / "docs"), "inner.txt")

    assert name == "inner-2.txt"
    assert (repos.own / "docs" / "inner.txt").read_text() == "inner 1"
    assert (repos.own / "docs" / "inner-2.txt").read_text() == "original 1"
    assert not (repos.own / "keep.txt").exists()


def test_free_name_creates_nothing(repos):
    before = snapshot(repos, folders=True)

    assert free_name(str(repos.own), "keep.txt", is_taken={"keep-2.txt"}.__contains__) == "keep-3.txt"
    assert free_name(str(repos.own), "other.txt") == "other.txt"
    assert snapshot(repos, folders=True) == before


def test_simultaneous_writers_each_keep_their_file(repos):
    calls = [
        lambda n=n: place_new_file(str(repos.own), "same.txt", writing(f"writer {n}".encode())) for n in range(12)
    ]

    names = repos.run_in_threads(*calls)

    assert len(set(names)) == 12
    assert [(repos.own / name).read_bytes() for name in names] == [f"writer {n}".encode() for n in range(12)]
