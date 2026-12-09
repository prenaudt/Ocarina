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
    ("text", "expected"),
    [
        ("377", 0o377),
        ("001", 0o001),
        ("000", 0),
        ("-", None),
    ],
)
def test_parse_reach_uses_octal(
    text: str,
    expected: int | None,
) -> None:
    assert parse_reach(text) == expected
