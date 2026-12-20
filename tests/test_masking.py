"""Personal data is masked before anything reaches traces or logs (milestone 6)."""

from __future__ import annotations

import logging
import sys

import pytest

from copilot.masking import MaskingFilter, masker


@pytest.mark.parametrize(("text", "label"), [
    ("write to maya.okafor@northwind.example please", "<EMAIL_ADDRESS>"),
    ("call me on +1 415 555 0132 after 5", "<PHONE_NUMBER>"),
    ("card 4111 1111 1111 1111 was charged", "<CREDIT_CARD>"),
    ("our IBAN is DE89 3704 0044 0532 0130 00", "<IBAN_CODE>"),
    ("login from 203.0.113.42 was blocked", "<IP_ADDRESS>"),
])
def test_personal_data_is_replaced_by_its_label(text, label):
    masked = masker().text(text)
    assert label in masked
    assert masked.count("<") == 1, masked


def test_case_identifiers_and_amounts_survive():
    text = ("Ticket T-000123, invoice INV-000006, workspace W-00001, charge ch_0000123: refund "
            "$200.00 issued on 2026-12-01 under policy refund-policy v3.")
    assert masker().text(text) == text


def test_nested_values_are_masked_and_shapes_kept():
    value = {"messages": [{"role": "user", "content": "I am ops@acme.example"}],
             "n": 3, "ok": True, "none": None}
    out = masker().value(value)
    assert out == {"messages": [{"role": "user", "content": "I am <EMAIL_ADDRESS>"}],
                   "n": 3, "ok": True, "none": None}


def test_log_records_are_masked():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "reply sent to %s", ("ana@corp.example",),
                               None)
    assert MaskingFilter().filter(record) is True
    assert record.getMessage() == "reply sent to <EMAIL_ADDRESS>"
    plain = logging.LogRecord("x", logging.INFO, __file__, 1, "ticket %s done", (12,), None)
    MaskingFilter().filter(plain)
    assert plain.getMessage() == "ticket 12 done" and plain.args == (12,)


def test_first_log_line_through_the_filter_builds_the_masker_once(caplog):
    # Building the masker logs through Presidio's loggers; with the filter on the root
    # handler those records come back to the filter while the masker is being built.
    masker.cache_clear()
    root = logging.getLogger()
    handler = logging.StreamHandler()
    handler.setLevel(logging.DEBUG)
    handler.addFilter(MaskingFilter())
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.DEBUG)
    try:
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "call %s", ("+1 415 555 0134",),
                                   None)
        handler.handle(record)
        assert record.getMessage() == "call <PHONE_NUMBER>"
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def test_tracebacks_are_masked():
    try:
        raise ValueError("no account for ana@corp.example")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "lookup failed", None, sys.exc_info())
    MaskingFilter().filter(record)
    text = logging.Formatter().format(record)
    assert "ana@corp.example" not in text
    assert "no account for <EMAIL_ADDRESS>" in text and "Traceback" in text
