"""OutgoingFileResolver: references to bytes, all-or-nothing."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace

import pytest
from services.a2a_client.codes import A2AErrorCode as C
from services.a2a_client.outgoing_files import (
    OutgoingFileResolver,
    OutgoingFilesRejected,
)
from utils.a2a_client_config import get_a2a_client_config

CFG = replace(
    get_a2a_client_config(),
    send_max_files=3,
    send_max_file_bytes=100,
    send_max_total_bytes=150,
)


class FakeFms:
    def __init__(self, base, per_conv):
        self.tmp_base_folder = str(base)
        self.per_conv = per_conv
        self.asked = []

    async def list_attached_files(
        self, agent_id, user_context=None, conversation_id=None
    ):
        self.asked.append(conversation_id)
        return self.per_conv.get(conversation_id, [])


def _entry(base, fid, name, data=b"x", mime=None, status="ready"):
    rel = f"conversations/{fid}/{name}"
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {
        "file_id": fid,
        "filename": name,
        "file_path": rel,
        "processing_status": status,
        "mime_type": mime,
    }


@pytest.fixture
def env(tmp_path):
    base = tmp_path / "base"
    work = tmp_path / "work"
    (work / "output").mkdir(parents=True)
    return base, work


_DEFAULT_UC = {"user_id": 1}


def run(fms, refs, work, pre=frozenset(), modes=None, conv="c1", cfg=CFG, uc=_DEFAULT_UC):
    return asyncio.run(
        OutgoingFileResolver(fms, cfg).resolve(
            refs,
            root_agent_id=1,
            user_context=uc,
            conversation_id=conv,
            working_dir=str(work),
            pre_turn_output=pre,
            accepted_modes=modes,
        )
    )


def test_by_name_and_id(env):
    base, work = env
    fms = FakeFms(
        base,
        {
            "c1": [
                _entry(base, "id1", "a.pdf", b"AAA", "application/pdf"),
                _entry(base, "id2", "b.txt", b"B"),
            ]
        },
    )
    files = run(fms, ["a.pdf", "id2"], work)
    assert [(f.name, f.media_type, f.data) for f in files] == [
        ("a.pdf", "application/pdf", b"AAA"),
        ("b.txt", "text/plain", b"B"),
    ]
    assert fms.asked == ["c1"]


@pytest.mark.parametrize(
    "ref",
    [
        "../a.pdf",
        "x/a.pdf",
        "x\\a.pdf",
        "/etc/passwd",
        "a\x00.pdf",
        "C:a.pdf",
        "..",
        "",
    ],
)
def test_path_refs_rejected(env, ref):
    base, work = env
    fms = FakeFms(base, {"c1": [_entry(base, "id1", "a.pdf")]})
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(fms, [ref], work)
    assert exc.value.problems == [(ref, C.A2A_FILE_REJECTED)]


def test_other_conversation_and_not_ready(env):
    base, work = env
    fms = FakeFms(
        base,
        {
            "c2": [_entry(base, "other", "o.txt")],
            "c1": [_entry(base, "p", "p.txt", status="processing")],
        },
    )
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(fms, ["other", "o.txt", "p"], work)
    assert {code for _, code in exc.value.problems} == {C.A2A_FILE_NOT_FOUND}
    assert len(exc.value.problems) == 3


def test_ambiguous_name(env):
    base, work = env
    fms = FakeFms(
        base, {"c1": [_entry(base, "i1", "d.txt"), _entry(base, "i2", "d.txt")]}
    )
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(fms, ["d.txt"], work)
    assert exc.value.problems == [("d.txt", C.A2A_FILE_REJECTED)]
    assert exc.value.ambiguous == {"d.txt": ["i1", "i2"]}
    assert len(run(fms, ["i1"], work)) == 1


def test_output_file_this_turn(env):
    base, work = env
    out = work / "output"
    (out / "new.csv").write_bytes(b"1,2")
    (out / "old.csv").write_bytes(b"0")
    (out / ".hidden").write_bytes(b"h")
    fms = FakeFms(base, {})
    files = run(fms, ["new.csv"], work, pre=frozenset({"old.csv"}))
    assert files[0].data == b"1,2" and files[0].media_type == "text/csv"
    for ref in ("old.csv", ".hidden"):
        with pytest.raises(OutgoingFilesRejected):
            run(fms, [ref], work, pre=frozenset({"old.csv"}))


def test_symlinks_rejected(env, tmp_path):
    base, work = env
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"s")
    os.symlink(secret, work / "output" / "link.txt")
    entry = _entry(base, "i1", "real.txt")
    os.symlink(secret, base / "conversations" / "i1" / "sl.txt")
    entry2 = dict(
        entry, file_id="i2", filename="sl.txt", file_path="conversations/i1/sl.txt"
    )
    fms = FakeFms(base, {"c1": [entry, entry2]})
    for ref in ("link.txt", "sl.txt"):
        with pytest.raises(OutgoingFilesRejected):
            run(fms, [ref], work)


def test_path_escape_entry_ignored(env):
    base, work = env
    fms = FakeFms(
        base,
        {
            "c1": [
                {
                    "file_id": "e",
                    "filename": "e",
                    "file_path": "../../etc/passwd",
                    "processing_status": "ready",
                }
            ]
        },
    )
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(fms, ["e"], work)
    assert exc.value.problems == [("e", C.A2A_FILE_NOT_FOUND)]


def test_caps_all_or_nothing(env):
    base, work = env
    fms = FakeFms(
        base,
        {
            "c1": [
                _entry(base, "a", "a.txt", b"x" * 90),
                _entry(base, "b", "b.txt", b"x" * 90),
                _entry(base, "big", "big.txt", b"x" * 101),
            ]
        },
    )
    with pytest.raises(OutgoingFilesRejected) as exc:  # per-file
        run(fms, ["a.txt", "big.txt"], work)
    assert exc.value.problems == [("big.txt", C.A2A_FILES_TOO_LARGE)]
    with pytest.raises(OutgoingFilesRejected) as exc:  # total
        run(fms, ["a.txt", "b.txt"], work)
    assert exc.value.problems == [("b.txt", C.A2A_FILES_TOO_LARGE)]
    with pytest.raises(OutgoingFilesRejected) as exc:  # count
        run(fms, ["a", "b", "big", "x"], work)
    assert {c for _, c in exc.value.problems} == {C.A2A_FILES_TOO_LARGE}
    assert len(exc.value.problems) == 4


def test_mime_rule(env):
    base, work = env
    fms = FakeFms(
        base,
        {"c1": [_entry(base, "p", "p.png", b"x"), _entry(base, "d", "d.pdf", b"x")]},
    )
    modes = ("text/plain", "application/pdf")
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(fms, ["p.png", "d.pdf"], work, modes=modes)
    assert exc.value.problems == [("p.png", C.A2A_FILE_TYPE_NOT_ACCEPTED)]
    assert len(run(fms, ["p.png", "d.pdf"], work, modes=None)) == 2
    assert len(run(fms, ["p.png"], work, modes=("image/*",))) == 1
    assert len(run(fms, ["p.png"], work, modes=("*/*",))) == 1


def test_no_user_id_skips_attached_files(env):
    base, work = env
    (work / "output" / "new.txt").write_bytes(b"n")
    fms = FakeFms(base, {"c1": [_entry(base, "i1", "a.txt")]})
    for uc in (None, {}, {"app_id": 1}):
        with pytest.raises(OutgoingFilesRejected):
            run(fms, ["a.txt"], work, uc=uc)
        assert run(fms, ["new.txt"], work, uc=uc)[0].data == b"n"
    assert fms.asked == []


def test_symlink_swapped_after_lstat_is_refused(env, tmp_path, monkeypatch):
    from services.a2a_client import outgoing_files as of

    base, work = env
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"s")
    (work / "output" / "doc.txt").write_bytes(b"ok")
    real = of._read_checked

    def swap_then_read(path, ino, dev, limit):
        os.unlink(path)
        os.symlink(secret, path)
        return real(path, ino, dev, limit)

    monkeypatch.setattr(of, "_read_checked", swap_then_read)
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(FakeFms(base, {}), ["doc.txt"], work)
    assert exc.value.problems == [("doc.txt", C.A2A_FILE_REJECTED)]


def test_regular_file_replaced_after_lstat_is_refused(env, monkeypatch):
    from services.a2a_client import outgoing_files as of

    base, work = env
    target = work / "output" / "doc.txt"
    target.write_bytes(b"ok")
    real = of._read_checked

    def replace_then_read(path, ino, dev, limit):
        keep = os.open(path, os.O_RDONLY)  # keeps the old inode alive
        os.unlink(path)
        with open(path, "wb") as fh:
            fh.write(b"other")
        try:
            return real(path, ino, dev, limit)
        finally:
            os.close(keep)

    monkeypatch.setattr(of, "_read_checked", replace_then_read)
    with pytest.raises(OutgoingFilesRejected):
        run(FakeFms(base, {}), ["doc.txt"], work)


def test_empty_mime_rejected_by_modes():
    from services.a2a_client.card_policy import mime_accepted

    assert not mime_accepted("", ("text/plain",))


def test_invalid_only_modes_reject_every_file(env):
    from services.a2a_client.card_policy import accepted_input_modes
    from services.a2a_client.types import AgentCardInfo

    base, work = env
    modes = accepted_input_modes(
        AgentCardInfo(name="r", default_input_modes=("jpeg", "evil.com/x"))
    )
    assert modes == frozenset()
    out = work / "output"
    (out / "pic.jpg").write_bytes(b"1")
    with pytest.raises(OutgoingFilesRejected) as exc:
        run(FakeFms(base, {}), ["pic.jpg"], work, modes=modes)
    assert exc.value.problems == [("pic.jpg", C.A2A_FILE_TYPE_NOT_ACCEPTED)]
