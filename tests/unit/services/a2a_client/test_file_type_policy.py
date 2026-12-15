"""Type policy of files received from a remote agent."""

from __future__ import annotations

import pytest
from services.a2a_client.file_type_policy import ext_for_mime, is_dangerous


@pytest.mark.parametrize(
    ("mime", "name"),
    [
        ("image/svg+xml", None),
        ("TEXT/HTML; charset=utf-8", "x.txt"),
        ("application/pdf", "x.html"),
        (None, "run.EXE"),
        (None, "a/b\\c.ps1"),
        ("application/octet-stream", "x.exe."),
        ("application/java-archive", None),
        ("text/xml", None),
        ("application/x-httpd-php", None),
        (None, "m.docm"),
        (None, "x.XML"),
        (None, "a.iso"),
    ],
)
def test_dangerous(mime, name):
    assert is_dangerous(mime, name)


@pytest.mark.parametrize(
    ("mime", "name"),
    [
        ("application/pdf", "r.pdf"),
        ("text/csv", "d.csv"),
        (None, None),
        ("image/png", "exe"),
    ],
)
def test_safe(mime, name):
    assert not is_dangerous(mime, name)


def test_ext_for_mime():
    assert ext_for_mime("application/pdf") == ".pdf"
    assert ext_for_mime("application/pdf; x=y") == ".pdf"
    assert ext_for_mime("application/x-unknown-thing") == ".bin"
    assert ext_for_mime(None) == ".bin"
