"""Type policy for files received from a remote agent (plan.md AD-12). Pure, stdlib only."""

from __future__ import annotations

import mimetypes
import os
import re

DANGEROUS_MIME_TYPES: frozenset[str] = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "text/ecmascript",
        "application/x-msdownload",
        "application/x-msdos-program",
        "application/x-dosexec",
        "application/vnd.microsoft.portable-executable",
        "application/x-msi",
        "application/x-sh",
        "application/x-csh",
        "application/java-archive",
        "application/vnd.android.package-archive",
        "application/x-apple-diskimage",
        "application/hta",
        "text/xml",
        "application/xml",
        "multipart/related",
        "application/x-httpd-php",
    }
)

DANGEROUS_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz", ".js", ".mjs", ".cjs", ".exe", ".dll", ".com",
        ".scr", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".wsf", ".hta", ".sh", ".jar", ".apk", ".dmg", ".lnk",
        ".reg", ".xml", ".xsl", ".mht", ".mhtml", ".pif", ".cpl", ".msc", ".msp", ".jse", ".vbe", ".wsh",
        ".psm1", ".scf", ".url", ".desktop", ".appimage", ".iso", ".img", ".vhd", ".vhdx", ".docm", ".xlsm",
        ".pptm",
    }
)  # fmt: skip


def normalize_mime(mime: str | None) -> str:
    """Lower-cased MIME type without parameters (``text/html; charset=x`` -> ``text/html``)."""
    return (mime or "").split(";", 1)[0].strip().lower()


_MIME_TOKEN = r"[a-z0-9][a-z0-9!#$&^_.+-]{0,40}"
_MIME_MODE_RE = re.compile(rf"(?:{_MIME_TOKEN}/(?:\*|{_MIME_TOKEN})|\*/\*)")
# IANA top-level types: a host-like value such as ``evil.com/collect`` matches the token grammar but not these.
_MIME_TOP_LEVEL = frozenset(
    {"application", "audio", "chemical", "font", "image", "message", "model", "multipart", "text", "video", "example", "*"}
)


def is_mime_mode(value: str | None) -> bool:
    """True for a real (lower-cased, parameter-free) MIME type or wildcard such as ``image/*``."""
    return (
        bool(value)
        and _MIME_MODE_RE.fullmatch(value) is not None
        and value.split("/", 1)[0] in _MIME_TOP_LEVEL
    )


def is_dangerous(mime: str | None, filename: str | None) -> bool:
    """True when the declared MIME type or the file extension is on the deny list."""
    if normalize_mime(mime) in DANGEROUS_MIME_TYPES:
        return True
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    return (
        os.path.splitext(name.strip().rstrip(". "))[1].lower() in DANGEROUS_EXTENSIONS
    )


def ext_for_mime(mime: str | None) -> str:
    """File extension (with dot) for ``mime``; ``.bin`` when unknown."""
    base = normalize_mime(mime)
    return (mimetypes.guess_extension(base) if base else None) or ".bin"
