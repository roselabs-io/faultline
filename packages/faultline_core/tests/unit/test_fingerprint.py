import json

import pytest

from faultline_core.fingerprint import fingerprint, normalise_message

PREFIX = "/app/shop/"

TRACEBACK = """Traceback (most recent call last):
  File "/usr/lib/python3.12/site-packages/starlette/routing.py", line 10, in handle
    await app()
  File "/app/shop/sessions.py", line 42, in load
    return read(session_id)
  File "/app/shop/store.py", line 7, in read
    raise KeyError(session_id)
KeyError: 'abc'"""


def traceback_with(line: int, key: str) -> str:
    return TRACEBACK.replace("line 42", f"line {line}").replace("'abc'", key)


def test_python_traceback_fields() -> None:
    result = fingerprint("shop", f"session lookup failed\n{TRACEBACK}", PREFIX)
    assert result.error_type == "KeyError"
    assert result.message == "session lookup failed"
    assert result.frame == "/app/shop/sessions.py:load"


def test_traceback_without_log_message_uses_exception_message() -> None:
    result = fingerprint("shop", TRACEBACK, PREFIX)
    assert result.message == "<str>"


def test_json_entry_with_exc_info() -> None:
    entry = json.dumps({"level": "error", "message": "session lookup failed", "exc_info": TRACEBACK})
    assert fingerprint("shop", entry, PREFIX) == fingerprint("shop", f"session lookup failed\n{TRACEBACK}", PREFIX)


@pytest.mark.parametrize(
    "first, second",
    [
        ("job 1234 failed for user 77", "job 98 failed for user 5"),
        ("lookup 3f2b8c1e-1111-4222-8333-944455556666 failed", "lookup 00000000-0000-4000-8000-000000000000 failed"),
        ("object 0x7f3a9c1b2d40 leaked", "object 0x55d0c8e1 leaked"),
        ("token 9f86d081884c7d65 rejected", "token a1b2c3d4e5f60718 rejected"),
        ("token deadbeef rejected", "token deadbee1 rejected"),
        ("cannot open 'a.txt'", 'cannot open "b/c.log"'),
        ("expired at 2026-10-24T12:00:00Z", "expired at 2026-10-25 01:02:03,456+02:00"),
        ("retry in 1.5 seconds", "retry in 30 seconds"),
    ],
)
def test_variable_parts_do_not_change_the_fingerprint(first: str, second: str) -> None:
    assert fingerprint("app", first).digest == fingerprint("app", second).digest


def test_line_numbers_and_values_in_a_traceback_do_not_change_the_fingerprint() -> None:
    first = fingerprint("shop", traceback_with(42, "'abc'"), PREFIX)
    second = fingerprint("shop", traceback_with(57, "'xyz'"), PREFIX)
    assert first.digest == second.digest


@pytest.mark.parametrize(
    "first, second",
    [
        ("disk full", "connection refused"),
        ("failed with 3 retries", "failed with 3 retries and a timeout"),
        ("can't connect", "can't parse"),
    ],
)
def test_different_messages_differ(first: str, second: str) -> None:
    assert fingerprint("app", first).digest != fingerprint("app", second).digest


def test_different_application_error_type_or_frame_differ() -> None:
    base = fingerprint("shop", TRACEBACK, PREFIX)
    assert fingerprint("deid", TRACEBACK, PREFIX).digest != base.digest
    assert fingerprint("shop", TRACEBACK.replace("KeyError", "ValueError"), PREFIX).digest != base.digest
    assert fingerprint("shop", TRACEBACK.replace("sessions.py", "other.py"), PREFIX).digest != base.digest


def test_multiline_exception_message_keeps_the_error_type() -> None:
    def entry(error_type: str) -> str:
        exc_info = TRACEBACK.replace("KeyError: 'abc'", f"{error_type}: bad\ncontext")
        return json.dumps({"message": "operation failed", "exc_info": exc_info})

    first = fingerprint("shop", entry("ValueError"), PREFIX)
    assert first.error_type == "ValueError"
    assert first.digest != fingerprint("shop", entry("TypeError"), PREFIX).digest


def test_frame_outside_the_prefix_is_ignored() -> None:
    assert fingerprint("shop", TRACEBACK, "/srv/").frame == ""
    assert fingerprint("shop", TRACEBACK).frame == ""


def test_chained_traceback_uses_the_last_block() -> None:
    chained = (
        'Traceback (most recent call last):\n  File "/app/shop/a.py", line 1, in a\n    x\nOSError: boom\n\n'
        "During handling of the above exception, another exception occurred:\n\n" + TRACEBACK
    )
    result = fingerprint("shop", chained, PREFIX)
    assert result.error_type == "KeyError"
    assert result.frame == "/app/shop/sessions.py:load"


def test_json_without_a_known_message_key_falls_back_to_empty_message() -> None:
    assert fingerprint("app", json.dumps({"level": "error"})).message == ""


def test_malformed_json_is_plain_text() -> None:
    assert fingerprint("app", "{not json 12").message == "{not json <n>"


def test_normalise_message_placeholders() -> None:
    text = "at 12:00:01 user 'bob' id 42 uuid 3f2b8c1e-1111-4222-8333-944455556666 key 0xdeadbeef"
    assert normalise_message(text) == "at <ts> user <str> id <n> uuid <uuid> key <hex>"
