import logging

from freeapi.dashboard_logs import DashboardLogHandler, redact_log_message


def test_log_redaction_covers_credentials_and_image_payloads():
    message = (
        "Authorization: Bearer abc.def token=secret "
        "freeapi_abcdefghijklmnopqrstuvwxyz "
        "https://example.test/?access_token=value "
        "https://kloping.top/api/2fa0?secret=TOPSECRETVALUE "
        "https://app.devin.ai/auth/callback?code=ONE_TIME_CODE&state=OAUTH_STATE "
        "data:image/png;base64,ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    )
    redacted = redact_log_message(message)
    assert "abc.def" not in redacted
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "access_token=value" not in redacted
    assert "TOPSECRETVALUE" not in redacted
    assert "ONE_TIME_CODE" not in redacted
    assert "OAUTH_STATE" not in redacted
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in redacted
    assert redacted.count("[REDACTED]") >= 4


def test_dashboard_handler_stores_only_redacted_rendered_message():
    handler = DashboardLogHandler()
    record = logging.LogRecord(
        "freeapi.test", logging.INFO, __file__, 1, "token=%s", ("private",), None
    )
    handler.emit(record)
    assert handler.entries()[0]["message"] == "token=[REDACTED]"
