"""Log redaction helpers shared by outbound HTTP integrations."""

import logging


class _RedactHttpxRequestUrls(logging.Filter):
    """Prevent HTTPX's INFO request log from exposing webhook credentials."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "httpx" and "HTTP Request:" in str(record.msg):
            record.msg = "HTTP request completed (URL redacted)"
            record.args = ()
        return True


def install_httpx_url_redaction() -> None:
    """Add the URL-redacting filter to the ``httpx`` logger once (idempotent)."""
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactHttpxRequestUrls) for f in httpx_logger.filters):
        httpx_logger.addFilter(_RedactHttpxRequestUrls())
