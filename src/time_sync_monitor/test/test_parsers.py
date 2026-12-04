from time_sync_monitor.core import (
    KernelPpsMonitor,
    parse_reach,
)


def test_parse_pps_timestamp() -> None:
    timestamp, sequence = KernelPpsMonitor.parse_pps_timestamp(
        "1763500000.123456789#42"
    )

    assert timestamp == 1763500000.123456789
    assert sequence == 42


def test_parse_reach_uses_octal() -> None:
    assert parse_reach("377") == 0o377
    assert parse_reach("001") == 1
    assert parse_reach("-") is None