"""
Mailer transport fallback (2026-12-07).

The freshness watchdog's first live alert died on Resend 403 ("domain not verified" —
a CI secret carried a stale From domain), and send_email returned False without ever
trying SMTP: a configured-but-failing Resend silently swallowed EVERY mailer email
(digests, invitations, alerts). Contract now:
  * Resend success → sent, SMTP untouched;
  * Resend failure + SMTP configured → SMTP tried;
  * Resend failure + no SMTP → False (loud, not silent-success);
  * Resend unconfigured → SMTP as before.

Run: python -m pytest tests/test_mailer_fallback.py -q
"""

from __future__ import annotations

import backend.mailer as mailer


class _FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def sendmail(self, frm, to, msg):
        _FakeSMTP.sent.append((frm, to, msg))


def _env(monkeypatch, resend_result, smtp=True):
    _FakeSMTP.sent = []
    monkeypatch.setattr(mailer, "_send_resend", lambda *a, **k: resend_result)
    cfg = ("smtp.example", 587, "user", "pass", "Covenant Path <noreply@x.org>") if smtp \
        else (None, 587, None, None, "Covenant Path <noreply@x.org>")
    monkeypatch.setattr(mailer, "_smtp_config", lambda: cfg)
    monkeypatch.setattr(mailer.smtplib, "SMTP", _FakeSMTP)


def test_resend_success_skips_smtp(monkeypatch):
    _env(monkeypatch, True)
    assert mailer.send_email("a@b.c", "s", "<p>x</p>") is True
    assert _FakeSMTP.sent == []


def test_resend_failure_falls_back_to_smtp(monkeypatch):
    _env(monkeypatch, False)
    assert mailer.send_email("a@b.c", "s", "<p>x</p>") is True
    assert len(_FakeSMTP.sent) == 1 and _FakeSMTP.sent[0][1] == ["a@b.c"]


def test_resend_failure_without_smtp_is_false(monkeypatch):
    _env(monkeypatch, False, smtp=False)
    assert mailer.send_email("a@b.c", "s", "<p>x</p>") is False


def test_resend_unconfigured_uses_smtp(monkeypatch):
    _env(monkeypatch, None)
    assert mailer.send_email("a@b.c", "s", "<p>x</p>") is True
    assert len(_FakeSMTP.sent) == 1
