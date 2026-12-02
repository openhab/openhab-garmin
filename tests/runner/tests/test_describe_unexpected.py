"""The engine's report for an exception it did not expect."""

from __future__ import annotations

from e2e.engine import describe_unexpected


def _raise_name_error() -> None:
    raise NameError("name 'ENV_KEY_PREFIX' is not defined")


def test_an_unexpected_exception_names_its_file_and_line() -> None:
    """Measured at `42ff821`: "unexpected NameError" cost two log reads.

    The launch loop turns an exception into `errored` with no verdict, so this
    message is often the only place a harness bug's origin survives.
    """
    try:
        _raise_name_error()
    except NameError as error:
        report = describe_unexpected(error)

    assert report.splitlines()[0] == (
        "unexpected NameError: name 'ENV_KEY_PREFIX' is not defined"
    )
    assert "at " in report
    assert "test_describe_unexpected.py:" in report
    assert "in _raise_name_error" in report


def test_an_exception_without_a_traceback_is_still_reported() -> None:
    assert describe_unexpected(ValueError("no traceback")) == (
        "unexpected ValueError: no traceback"
    )
