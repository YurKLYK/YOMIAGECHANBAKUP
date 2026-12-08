from src.email_reporter import EmailReporter, redact


def test_redacts_secrets_and_url_queries():
    text = redact("token=abc password: xyz https://example.com/a?sig=secret")
    assert "abc" not in text and "xyz" not in text and "sig=secret" not in text


def test_disabled_reporter_does_not_send():
    reporter = EmailReporter(enabled=False, host="smtp.example.com",
                             sender="bot@example.com", recipient="muse@example.com")
    assert reporter.send_sync("test", "body") is False


def test_message_subject_and_body_are_redacted():
    reporter = EmailReporter(enabled=True, host="smtp.example.com",
                             sender="bot@example.com", recipient="muse@example.com")
    message = reporter.build_message("error token=abc", "secret=xyz")
    assert "abc" not in message["Subject"]
    assert "xyz" not in message.get_content()
