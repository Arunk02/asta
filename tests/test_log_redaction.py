"""9 Dec: uvicorn logged every websocket connect whole — `/ws?token=<API token>` —
so the token sat in server.log in plain text. Query credentials are masked."""

import logging

from app import logsetup


def test_query_credentials_are_masked():
    line = '127.0.0.1:1 - "WebSocket /ws/voice-mode?token=abcDEF123_-xyz" [accepted]'
    assert logsetup.redact(line) == '127.0.0.1:1 - "WebSocket /ws/voice-mode?token=<redacted>" [accepted]'
    assert logsetup.redact("/x?a=1&sig=Zz%2Fq&b=2") == "/x?a=1&sig=<redacted>&b=2"
    assert logsetup.redact("/api/health") == "/api/health"


def test_an_access_record_keeps_its_shape(capsys):
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                            '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:1", "GET", "/api/status?token=s3cr3tvalue", "1.1", 200), None)
    assert logsetup.RedactSecrets().filter(rec)
    assert rec.args[2] == "/api/status?token=<redacted>" and rec.args[4] == 200
    assert "s3cr3tvalue" not in rec.getMessage()


def test_apply_puts_the_filter_on_uvicorns_handlers():
    lg = logging.getLogger("uvicorn.error")
    h = logging.StreamHandler()
    lg.addHandler(h)
    try:
        logsetup.apply()
        assert any(isinstance(f, logsetup.RedactSecrets) for f in h.filters)
    finally:
        lg.removeHandler(h)
