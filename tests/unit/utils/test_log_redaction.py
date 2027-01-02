import logging

import pytest

from utils.log_redaction import _RedactHttpxRequestUrls, install_httpx_url_redaction


@pytest.fixture
def httpx_logger():
    lg = logging.getLogger("httpx")
    saved = list(lg.filters)
    yield lg
    lg.filters[:] = saved


def _record(msg):
    return logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, (), None)


def test_url_with_secret_is_redacted(httpx_logger):
    install_httpx_url_redaction()
    rec = _record('HTTP Request: POST https://x.example/rpc?key=secret "HTTP/1.1 200 OK"')
    assert httpx_logger.filter(rec)
    assert "secret" not in rec.getMessage()
    assert "redacted" in rec.getMessage()


def test_other_messages_untouched(httpx_logger):
    install_httpx_url_redaction()
    rec = _record("something else")
    httpx_logger.filter(rec)
    assert rec.getMessage() == "something else"


def test_install_twice_adds_one_filter(httpx_logger):
    install_httpx_url_redaction()
    install_httpx_url_redaction()
    assert sum(isinstance(f, _RedactHttpxRequestUrls) for f in httpx_logger.filters) == 1
