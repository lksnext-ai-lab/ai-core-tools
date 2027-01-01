"""Type policy of files received from a remote agent."""

from __future__ import annotations

import pytest
from utils.file_type_policy import ext_for_mime, is_dangerous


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


@pytest.mark.parametrize(
    "extension",
    [
        ".xht", ".xhtm", ".dotm", ".xltm", ".xlam", ".xlsb", ".potm", ".ppsm", ".ppam", ".sldm", ".xll",
        ".xla", ".ppa", ".wsc", ".sct", ".ps1xml", ".inf", ".mde", ".accde", ".application", ".gadget",
        ".settingcontent-ms",
        ".deb", ".rpm", ".msix", ".appx", ".msixbundle", ".appxbundle", ".pkg", ".so", ".elf", ".jnlp",
        ".chm",
    ],
)
def test_macro_files_installers_and_binaries_are_refused(extension):
    assert is_dangerous(None, f"file{extension}")
    assert is_dangerous("application/octet-stream", f"FILE{extension.upper()}")


@pytest.mark.parametrize("extension", [".py", ".pyw", ".php", ".rb", ".pl", ".bash", ".zsh"])
def test_code_scripts_are_accepted(extension):
    assert not is_dangerous(None, f"script{extension}")
    assert not is_dangerous("text/plain", f"script{extension}")


def test_ext_for_mime():
    assert ext_for_mime("application/pdf") == ".pdf"
    assert ext_for_mime("application/pdf; x=y") == ".pdf"
    assert ext_for_mime("application/x-unknown-thing") == ".bin"
    assert ext_for_mime(None) == ".bin"
