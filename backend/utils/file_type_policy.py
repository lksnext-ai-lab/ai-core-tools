"""Deny list of file types the platform does not accept from untrusted producers. Pure, stdlib only.

Used for files received from remote A2A agents and for files an agent saves to a repository.
"""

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

# Source code of scripting languages (.py .pyw .php .rb .pl .bash .zsh ...) is left out on purpose: it is ordinary
# work material. An agent can save it (stored without indexing); a remote file declared as PHP is still refused by
# its MIME type.
DANGEROUS_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Active web content
        ".html", ".htm", ".xhtml", ".xhtm", ".xht", ".shtml", ".svg", ".svgz", ".js", ".mjs", ".cjs", ".xml",
        ".xsl", ".xslt", ".mht", ".mhtml", ".hta",
        # Windows and shell scripts, shortcuts and settings
        ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".jse", ".wsf", ".wsh", ".sh", ".lnk", ".url", ".reg",
        ".scf", ".desktop", ".wsc", ".sct", ".ps1xml", ".settingcontent-ms",
        # Executables, installers and packages
        ".exe", ".dll", ".com", ".scr", ".pif", ".cpl", ".msc", ".msi", ".msp", ".msix", ".msixbundle", ".appx",
        ".appxbundle", ".jar", ".jnlp", ".apk", ".dmg", ".pkg", ".deb", ".rpm", ".so", ".elf", ".appimage", ".chm",
        ".application", ".gadget", ".inf", ".msu", ".cab", ".run", ".command",
        # Disk images
        ".iso", ".img", ".vhd", ".vhdx", ".vmdk", ".vdi", ".wim",
        # Office files that run macros, and Excel add-ins
        ".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".xlsb", ".xll", ".pptm", ".potm", ".ppsm", ".ppam", ".sldm",
        ".xla", ".ppa", ".mde", ".accde",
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
