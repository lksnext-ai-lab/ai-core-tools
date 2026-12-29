"""Log redaction helpers shared by outbound HTTP integrations."""

import logging


_LOGGER_NAMES = ("httpx", "httpx2")


class _RedactHttpxRequestUrls(logging.Filter):
    """Prevent the INFO request log of HTTPX and httpx2 from exposing credentials in URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in _LOGGER_NAMES and "HTTP Request:" in str(record.msg):
            record.msg = "HTTP request completed (URL redacted)"
            record.args = ()
        return True


def install_httpx_url_redaction() -> None:
    """Add the URL-redacting filter to the ``httpx`` and ``httpx2`` loggers once (idempotent)."""
    for name in _LOGGER_NAMES:
        httpx_logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactHttpxRequestUrls) for f in httpx_logger.filters):
            httpx_logger.addFilter(_RedactHttpxRequestUrls())
