"""How stored files that users or agents put on the platform are sent back."""

from fastapi.responses import FileResponse


def attachment_response(path: str, filename: str) -> FileResponse:
    """A download that a browser saves and never renders, whatever the file is.

    Args:
        path: File to send.
        filename: Name offered to the user.

    Returns:
        A ``Content-Disposition: attachment`` response with a generic binary type and ``nosniff``.
    """
    return FileResponse(
        path=path,
        filename=filename,
        media_type="application/octet-stream",
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )
