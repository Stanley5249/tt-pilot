"""What the recorder read from registers of the chips, and what nobody may conclude from it."""

import pytest
from conftest import Op, Process, ask, collect, rows, workload
from test_evidence import step

from tt_pilot.evidence import open_evidence

MS = 1_000_000
# fmt: off
FIRMWARE = (
    "ENUM_VERSION", "DEVICE_ID", "ASIC_RO", "ASIC_IDD", "BOARD_ID_HIGH", "BOARD_ID_LOW",
    "ARC0_FW_VERSION", "ARC1_FW_VERSION", "ARC2_FW_VERSION", "ARC3_FW_VERSION",
    "SPIBOOTROM_FW_VERSION", "ETH_FW_VERSION", "DM_BL_FW_VERSION", "DM_APP_FW_VERSION",
    "DDR_STATUS", "ETH_STATUS0", "ETH_STATUS1", "PCIE_STATUS", "FAULTS", "ARC0_HEALTH",
    "ARC1_HEALTH", "ARC2_HEALTH", "ARC3_HEALTH", "FAN_SPEED", "AICLK", "AXICLK", "ARCCLK",
    "THROTTLER", "VCORE", "ASIC_TEMPERATURE", "VREG_TEMPERATURE", "BOARD_TEMPERATURE", "TDP", "TDC",
    "VDD_LIMITS", "THM_LIMITS", "WH_FW_DATE", "ASIC_TMON0", "ASIC_TMON1", "MVDDQ_POWER",
    "GDDR_TRAIN_TEMP0", "GDDR_TRAIN_TEMP1", "BOOT_DATE", "RT_SECONDS", "ETH_DEBUG_STATUS0",
    "ETH_DEBUG_STATUS1", "TT_FLASH_VERSION", "ETH_LOOPBACK_STATUS", "ETH_LIVE_STATUS",
    "FW_BUNDLE_VERSION",
)
# What chip 1 of an N300d gave after an L1 overrun on 2026-11-24. It starts with the last word.
SLIPPED = (
    0x130f0000, 0xba5e0001, 0x0, 0x2e78e, 0xbc4, 0x1000146, 0x11a0e00d, 0x22c0000, 0x22c0000, 0x0,
    0x22c0000, 0x30e0000, 0x75000, 0x81020000, 0x50c0000, 0x2222222, 0x11111122, 0x11111111, 0x0,
    0x0, 0x507ba0, 0x1e931e, 0x0, 0x322c, 0x3c, 0x3e801f4, 0x384, 0x21c, 0x0, 0x2d0, 0x38602a1, 0x0,
    0x2d2a29, 0x55000b, 0xa0000f, 0x3e80320, 0x53004b, 0x67160f31, 0x2a2a2929, 0x292e, 0x190000,
    0x0, 0x0, 0x6b171405, 0x518, 0xccdddd00, 0xdddddddd, 0x40100, 0x0, 0x30003,
)
# fmt: on


def test_a_slipped_firmware_block_gives_no_values(process: Process) -> None:
    workload(process, step(1, 10 * MS, 500))
    process.source(0, "firmware", FIRMWARE, 100 * MS)
    process.read_block(0, 20 * MS, [*SLIPPED[1:], SLIPPED[0]])
    process.read_block(0, 120 * MS, SLIPPED)
    db = open_evidence(collect(process))
    assert rows(
        db, "SELECT marker_at, aiclk_mhz, power_w, asic_c, core_mv FROM firmware ORDER BY before_ns"
    ) == [(0, 500, 11, 42.0625, 720), (1, None, None, None, None)]
    # Read by name, the voltage passes for a temperature of 45 degrees, and the raw words still show it.
    assert rows(db, "SELECT raw['ASIC_TEMPERATURE'] / 16 FROM firmware WHERE marker_at = 1") == [
        (45.0,)
    ]
    assert rows(db, "SELECT readings, bad_readings, peak_w FROM conditions") == [(2, 1, 11)]


def test_counters_wrap_once_but_never_guess(process: Process) -> None:
    workload(process, step(1, 10 * MS, 500))
    process.source(0, "dram", ("read", "requests"), 100 * MS, noc=0, channel=0, bank=3)
    process.read_block(0, 0, [2**32 - 10, 1])
    process.read_block(0, 100 * MS, [22, 3])
    process.read_block(0, 5_000 * MS, [23, 4])
    assert ask(
        process,
        "SELECT metric, from_ns, counted, bytes, error_ns, late FROM flows ORDER BY metric, from_ns",
    ) == [
        ("read", 50, 32, 1024, 100, False),
        ("read", 100 * MS + 50, None, None, 100, True),
        ("requests", 50, 2, None, 100, False),
        ("requests", 100 * MS + 50, None, None, 100, True),
    ]


@pytest.mark.parametrize(
    ("moment", "state", "values"),
    [
        (50 * MS, "covered", (5, 7)),
        (300 * MS, "gap: the next reading came late", (7, 9)),
        (700 * MS, "gap: no reading on both sides", (None, None)),
    ],
)
def test_a_moment_has_readings_around_it_or_a_gap(
    process: Process, moment: int, state: str, values: tuple[int | None, int | None]
) -> None:
    workload(process, step(1, 10 * MS, 500))
    process.source(0, "eth", ("sent",), 100 * MS, channel=8, queue=0)
    for at, value in ((0, 5), (100, 7), (600, 9)):
        process.read_block(0, at * MS, [value])
    assert ask(process, f"SELECT state, value, next_value FROM readings_at({moment})") == [
        (state, *values)
    ]


def test_traffic_counts_whole_steps_and_intervals(process: Process) -> None:
    workload(process, *(step(n, n * 10 * MS, 5 * MS) for n in range(1, 12)))
    for bank in (0, 1):
        process.source(bank, "dram", ("read",), 20 * MS, noc=0, channel=0, bank=bank)
        for at in range(0, 141, 20):
            process.read_block(bank, at * MS, [at * 1000 * (bank + 1)])
    # 32 and 64 bytes a microsecond, in steps of 10 ms
    assert ask(
        process,
        "SELECT chip, way, gb_per_s, mb_per_step, busiest, unevenness, covered_ms, gaps FROM traffic",
    ) == [(0, "read", 0.096, 0.96, 1, 1.333, 80, 0)]


def test_health_names_slipped_blocks_and_late_reads(process: Process) -> None:
    workload(process, step(1, 10 * MS, 500))
    process.source(0, "firmware", FIRMWARE, 100 * MS)
    process.read_block(0, 20 * MS, SLIPPED)
    process.define(kind="reading", opening=0, chip=0, group="eth", period_ns=100 * MS)
    process.source(1, "eth", ("sent",), 100 * MS, channel=8, queue=0)
    for at in (0, 100, 600):
        process.read_block(1, at * MS, [at])
    assert ask(
        process,
        """SELECT "check", value, level FROM health
        WHERE "check" LIKE '%slipped%' OR "check" LIKE '%late_reads%' ORDER BY ALL""",
    ) == [("chip0_late_reads_pct", 50, "note"), ("chip0_slipped_blocks", 1, "bad")]


def test_a_recording_without_readings_still_opens(process: Process) -> None:
    workload(process, step(1, 10_000, 500))
    recording = collect(process)
    for file in recording.files("readings"):
        file.unlink()
    db = open_evidence(recording)
    assert rows(db, "SELECT count(*) FROM traffic") == [(0,)]
    assert rows(db, "SELECT readings FROM conditions") == [(0,)]


def test_the_timeline_shows_what_nobody_read(process: Process) -> None:
    process.open_chip()
    process.capture(1, "AOperation")
    process.indexes[0, 0] += 5  # the oldest records of core 0 were gone
    process.replay([Op(1, 10 * MS, 500, replay=1)])
    process.replay([Op(1, 30 * MS, 500, replay=2, segment=1)])
    process.replay([Op(1, 99_999_000, 2000, replay=3, segment=1)])  # after the last clock reading
    process.open_chip(1)
    process.define(kind="unreadable", opening=0, chip=1, time_ns=7, last_ns=5 * MS, text="gone")
    for bank, values in ((0, [0, 1000, 3000]), (1, [0, 1000])):  # bank 1 missed its third read
        process.source(bank, "dram", ("read",), 20 * MS, noc=0, channel=0, bank=bank)
        for n, value in enumerate(values):
            process.read_block(bank, n * 20 * MS, [value])
    process.event("scheduler.schedule", 40 * MS, 41 * MS, (2, 1, 500_000, 1))
    db = open_evidence(collect(process))
    assert rows(
        db,
        "SELECT counter, start_ns, end_ns, value, error_ns FROM counters WHERE counter NOT LIKE '%memory' AND counter NOT LIKE '%cpu' ORDER BY ALL",
    ) == [
        ("chip 0 dram read", 50, 20 * MS + 50, 0.0032, 100),
        ("chip 0 dram read", 20 * MS + 50, 40 * MS + 50, None, 100),
        ("engine 4242 kv cache", 41 * MS, 41 * MS, 50.0, 0),
        ("engine 4242 running", 41 * MS, 41 * MS, 2.0, 0),
        ("engine 4242 waiting", 41 * MS, 41 * MS, 1.0, 0),
    ]
    assert rows(
        db,
        """SELECT chip, what, start_ns, if(end_ns = (SELECT ended_ns FROM run), 'end', end_ns::VARCHAR), error_ns
        FROM unread ORDER BY ALL""",
    ) == [
        (0, "first op records missing", 0, str(10 * MS), 1),
        (0, "no rate of dram read", 20 * MS + 50, str(40 * MS + 50), 100),
        (0, "op records skipped", 10 * MS + 500, str(30 * MS), 1),
        (1, "chip stopped answering", 5 * MS, "end", 0),
    ]
    assert rows(
        db, "SELECT track, error_ns FROM timeline WHERE name LIKE 'A%' ORDER BY start_ns"
    ) == [
        ("chip 0 ops", 1),
        ("chip 0 ops", 1),
        ("chip 0 ops", None),
    ]
    assert rows(db, "SELECT detail->>'step' FROM timeline WHERE name = 'scheduler.schedule'") == [
        ("0",)
    ]
    [(events,)] = rows(db, f"FROM perfetto(0, {50 * MS})")
    shown = [(e["ph"], e["name"]) for e in events if e["ph"] != "X"]  # type: ignore[index]
    assert ("C", "chip 0 dram read (GB/s)") in shown
    assert ("M", "thread_name") in shown
    assert sum(e["name"] == "chip stopped answering" for e in events) == 1  # type: ignore[index]


def test_wrap_limit_includes_read_uncertainty(process: Process) -> None:
    workload(process)
    process.source(0, "dram", ("read",), 100 * MS, noc=0, channel=0, bank=0)
    process.read_block(0, 0, [1])
    process.read_block(0, 4_000 * MS - 100, [2])
    assert ask(process, "SELECT bytes FROM flows") == [(None,)]


def test_traffic_with_unknown_interval_does_not_report_partial_rates(process: Process) -> None:
    workload(process)
    for bank in (0, 1):
        process.source(bank, "dram", ("read",), 2_000 * MS, noc=0, channel=0, bank=bank)
        for at in [10, 110, 4110] if bank == 0 else [10, 2010, 4110]:
            process.read_block(bank, at * MS, [at * 1000])
    assert ask(
        process,
        "SELECT gb_per_s, busiest_gb_per_s, busiest, unevenness, gaps FROM traffic",
    ) == [(None, None, None, None, 1)]
