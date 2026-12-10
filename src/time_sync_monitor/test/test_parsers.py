from __future__ import annotations

import pytest

from time_sync_monitor.core import (
    KernelPpsMonitor,
    parse_reach,
)


def test_parse_pps_timestamp() -> None:
    timestamp, sequence = KernelPpsMonitor.parse_pps_timestamp(
        "1763500000.123456789#42"
    )

    assert timestamp == pytest.approx(1763500000.123456789)
    assert sequence == 42


@pytest.mark.parametrize(
    'text',
    [
        '',
        'invalid',
        '1763500000.123456789',
        'not-a-timestamp#42',
        '1763500000.123456789#not-a-sequence',
    ],
)
def test_parse_pps_timestamp_rejects_invalid_input(
    text: str,
) -> None:
    timestamp, sequence = KernelPpsMonitor.parse_pps_timestamp(text)

    assert timestamp is None or sequence is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("377", 0o377),
        ("001", 0o001),
        ("000", 0),
        ("-", None),
        ('?', None),
        ('', None),
        ('invalid', None),
        ('888', None),
    ],
)
def test_parse_reach_uses_octal(
    text: str,
    expected: int | None,
) -> None:
    assert parse_reach(text) == expected
