#!/usr/bin/env python3
"""Tests for the 32-bit micros() rollover fix (device_time.py, record.py, analyze.py).

The firmware's `t_us` is a uint32 that wraps every 2**32 us (~71.6 min). These
tests feed synthetic streams that cross the wrap and check that the unwrapped
time is monotonic and continuous, that resets are reported instead of being
unwrapped, and that both tools use the unwrapped time while the CSV keeps the
raw `t_us`.

    cd pc
    python -m pytest tests/test_device_time.py     # or:
    python tests/test_device_time.py               # PASS / FAIL, exit code 0 / 1
"""
import csv
import io
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PCDIR = os.path.dirname(HERE)
sys.path.insert(0, PCDIR)   # for `import device_time`, `record`, `analyze`
sys.path.insert(0, HERE)    # for `import make_synthetic_session`

from device_time import UINT32, DeviceClock, DeviceResetError, unwrap_us  # noqa: E402

PERIOD = 10_000  # us, 100 Hz like the firmware


def raw_stream(n, t0_us, period=PERIOD, seq0=0):
    """n rows of (raw uint32 t_us, seq) starting at raw t0_us."""
    return [((t0_us + i * period) % UINT32, seq0 + i) for i in range(n)]


def raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    raise AssertionError(f"{fn.__name__} did not raise {exc_type.__name__}")


# --------------------------------------------------------------------------- #
# device_time
# --------------------------------------------------------------------------- #
def test_unwrap_across_single_wrap_with_seq():
    rows = raw_stream(200, UINT32 - 100 * PERIOD)       # wraps at row 100
    raws = [t for t, _ in rows]
    assert raws[99] > raws[100], "fixture should cross the wrap"
    clock = DeviceClock()
    out = [clock.update(t, s) for t, s in rows]
    steps = [b - a for a, b in zip(out, out[1:])]
    assert steps == [PERIOD] * 199
    assert out[0] == raws[0] and out[-1] == raws[0] + 199 * PERIOD
    assert out[-1] > UINT32                              # really 64-bit now
    assert clock.wraps == 1 and clock.resets == 0
    assert abs(clock.elapsed_s() - 1.99) < 1e-9


def test_unwrap_without_seq():
    raws = [t for t, _ in raw_stream(200, UINT32 - 37 * PERIOD)]
    out = unwrap_us(raws)
    assert [b - a for a, b in zip(out, out[1:])] == [PERIOD] * 199


def test_several_wraps_and_float_input():
    # 0.9 s per tick (under the 1 s/tick limit) so 3+ wraps take ~15k rows.
    period = 900_000
    n = 3 * UINT32 // period + 50
    rows = raw_stream(n, 123_456, period=period)
    # record.py parses fields with float(); pandas may hand back floats too.
    out = unwrap_us([float(t) for t, _ in rows], [float(s) for _, s in rows])
    assert all(b - a == period for a, b in zip(out, out[1:]))
    assert out[-1] - out[0] == (n - 1) * period
    assert out[-1] // UINT32 >= 3


def test_dropped_rows_keep_true_time():
    # seq skips (rows dropped on USB) while t_us keeps counting: time must too.
    rows = raw_stream(300, UINT32 - 150 * PERIOD)
    kept = rows[:140] + rows[175:]                        # drop 35 rows around the wrap
    out = unwrap_us([t for t, _ in kept], [s for _, s in kept])
    assert out[140] - out[139] == 36 * PERIOD
    assert out[-1] - out[0] == 299 * PERIOD


def test_reset_with_seq_restart_raises():
    rows = raw_stream(50, 5_000_000) + raw_stream(50, 1_200)   # reboot: seq and t_us restart
    exc = raises(DeviceResetError, unwrap_us, [t for t, _ in rows], [s for _, s in rows])
    assert exc.index == 50


def test_reset_after_long_uptime_is_not_mistaken_for_a_wrap():
    # Uptime > 35.8 min: a reset to small t_us looks like a forward rollover in
    # modular arithmetic. seq going back to 0 gives it away.
    rows = raw_stream(50, 3_500_000_000) + raw_stream(50, 2_000)
    exc = raises(DeviceResetError, unwrap_us, [t for t, _ in rows], [s for _, s in rows])
    assert exc.index == 50


def test_time_jump_too_long_for_seq_raises():
    rows = raw_stream(10, 1_000_000)
    rows.append(((rows[-1][0] + 600_000_000) % UINT32, rows[-1][1] + 1))  # 10 min in 1 tick
    exc = raises(DeviceResetError, unwrap_us, [t for t, _ in rows], [s for _, s in rows])
    assert exc.index == 10


def test_backwards_time_without_seq_raises():
    exc = raises(DeviceResetError, unwrap_us, [5_000_000, 5_010_000, 4_000_000])
    assert exc.index == 2


def test_splice_mode_keeps_axis_monotonic():
    rows = raw_stream(50, UINT32 - 20 * PERIOD) + raw_stream(50, 1_000)
    clock = DeviceClock(on_reset="splice")
    out = [clock.update(t, s) for t, s in rows]
    assert all(b > a for a, b in zip(out, out[1:]))
    assert clock.resets == 1 and clock.wraps == 1
    assert out[50] - out[49] == PERIOD                    # spliced with the last step


def test_rejects_non_uint32_values():
    for bad in (float("nan"), float("inf"), -1, UINT32, 1.5, "abc"):
        raises(ValueError, DeviceClock().update, bad)
    clock = DeviceClock()
    clock.update(0, 0)
    raises(ValueError, clock.update, 10_000, -3)


# --------------------------------------------------------------------------- #
# analyze.py
# --------------------------------------------------------------------------- #
class _AnalyzeArgs:
    squat_prominence = 1.5
    squat_min_interval = 1.0


def test_analyze_time_axis_continuous_across_wrap():
    import numpy as np

    import analyze
    from make_synthetic_session import EXPECTED, generate

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "session_wrap.csv")
        generate(path, seed=0, t0_us=UINT32 - 45_000_000)   # wrap 45 s in (active phase)
        df = analyze.load_session(path)

    raw = df["t_us"].to_numpy()
    assert raw.min() >= 0 and raw.max() < UINT32
    assert (np.diff(raw) < 0).sum() == 1, "raw t_us column must be kept as sent"
    d = np.diff(df["t_s"].to_numpy())
    assert np.all(d > 0) and np.allclose(d, 0.01, atol=1e-5)
    assert abs(df["t_s"].iloc[-1] - (len(df) - 1) / 100) < 1e-3
    assert df["t_dev_us"].iloc[-1] > UINT32

    _, summ = analyze.analyze_session(df, "session_wrap", _AnalyzeArgs())
    assert abs(summ["duration_s"] - 120.0) < 0.1
    assert abs(summ["baseline_hr"] - EXPECTED["baseline_hr"]) <= 3.0
    assert abs(summ["active_hr_mean"] - EXPECTED["active_hr"]) <= 4.0
    assert abs(summ["total_reps"] - EXPECTED["reps"]) <= 1
    assert abs(summ["hrr60_bpm"] - EXPECTED["hrr60"]) <= 5.0


def test_analyze_matches_unwrapped_reference():
    # The same session with and without a wrap must give identical results.
    import analyze
    from make_synthetic_session import generate

    with tempfile.TemporaryDirectory() as tmp:
        p0, p1 = os.path.join(tmp, "session_a.csv"), os.path.join(tmp, "session_b.csv")
        generate(p0, seed=3)
        generate(p1, seed=3, t0_us=UINT32 - 75_000_000)
        df0, df1 = analyze.load_session(p0), analyze.load_session(p1)
    assert (df0["t_s"] - df1["t_s"]).abs().max() < 1e-9
    _, s0 = analyze.analyze_session(df0, "x", _AnalyzeArgs())
    _, s1 = analyze.analyze_session(df1, "x", _AnalyzeArgs())
    assert s0 == s1


def test_analyze_reports_device_reset():
    import analyze
    from make_synthetic_session import HEADER

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "session_reset.csv")
        rows = raw_stream(40, 9_000_000) + raw_stream(40, 500)
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            for t, s in rows:
                w.writerow([0, t, s, 2048, 1500] + [0.0] * 6 + ["nan"] * 5 + ["rest"])
        exc = raises(DeviceResetError, analyze.load_session, path)
    assert "CSV line 42" in str(exc), str(exc)


# --------------------------------------------------------------------------- #
# record.py
# --------------------------------------------------------------------------- #
def _import_record():
    """Import record.py; stub pyserial if it isn't installed (no port is opened)."""
    if "serial" not in sys.modules:
        try:
            import serial  # noqa: F401
        except ImportError:
            stub = types.ModuleType("serial")
            stub.SerialException = type("SerialException", (OSError,), {})
            stub.tools = types.ModuleType("serial.tools")
            stub.tools.list_ports = types.ModuleType("serial.tools.list_ports")
            sys.modules.update({"serial": stub, "serial.tools": stub.tools,
                                "serial.tools.list_ports": stub.tools.list_ports})
    import record
    return record


class FakeSerial:
    """Hands record.Recorder pre-made lines, then stops it."""

    def __init__(self, lines, rec_holder, on_line=None):
        self.lines = list(lines)
        self.i = 0
        self.rec_holder = rec_holder
        self.on_line = on_line

    def readline(self):
        if self.on_line:
            self.on_line(self.i)
        if self.i >= len(self.lines):
            self.rec_holder[0].stop()
            return b""
        line = self.lines[self.i]
        self.i += 1
        return line


def _firmware_line(t_us, seq):
    return (f"{t_us},{seq},2048,1500,0.1,0.2,9.8,0,0,0,1,2,3,30.00,25.00\n").encode()


def _run_recorder(rows, marks_at=()):
    record = _import_record()
    data, events = io.StringIO(), io.StringIO()
    holder = []
    marks_at = dict(marks_at)

    def on_line(i):
        if i in marks_at:
            holder[0].mark(marks_at[i], kind="state")

    ser = FakeSerial([_firmware_line(t, s) for t, s in rows], holder, on_line)
    rec = record.Recorder(ser, csv.writer(data), data, csv.writer(events), events,
                          window_pts=len(rows) + 10)
    holder.append(rec)
    rec.run()
    return rec, data.getvalue(), events.getvalue()


def test_record_time_axis_continuous_across_wrap():
    n = 6000                                              # 60 s at 100 Hz
    rows = raw_stream(n, UINT32 - 30 * 100 * PERIOD)      # wrap 30 s in
    rec, data, events = _run_recorder(rows, marks_at={1000: "rest", 4500: "active"})

    snap = rec.snapshot()
    ts = snap["t_s"]
    assert len(ts) == n
    d = [b - a for a, b in zip(ts, ts[1:])]
    assert all(abs(x - 0.01) < 1e-9 for x in d), "live time axis must be continuous"
    assert abs(ts[-1] - (n - 1) * 0.01) < 1e-9
    assert rec.clock.wraps == 1 and rec.clock.resets == 0 and rec.drops == 0

    # The data CSV keeps the raw uint32 stamp exactly as the firmware sent it.
    written = [int(r[1]) for r in csv.reader(io.StringIO(data))]
    assert written == [t for t, _ in rows]

    # Markers after the wrap land at the right unwrapped time; the events CSV
    # still carries the raw t_us and seq for joining.
    ev = {e["label"]: e["t_s"] for e in rec.events}
    assert abs(ev["rest"] - 999 * 0.01) < 1e-9
    assert abs(ev["active"] - 4499 * 0.01) < 1e-9
    ev_rows = list(csv.reader(io.StringIO(events)))
    assert [r[4] for r in ev_rows] == ["rest", "active"]
    assert int(ev_rows[1][1]) == rows[4499][0] and int(ev_rows[1][2]) == 4499


def test_record_survives_device_reset():
    rows = raw_stream(300, UINT32 - 100 * PERIOD) + raw_stream(300, 800)
    rec, data, _ = _run_recorder(rows)
    ts = rec.snapshot()["t_s"]
    assert len(ts) == 600 and all(b > a for a, b in zip(ts, ts[1:]))
    assert rec.clock.resets == 1
    assert data.count("\n") == 600                        # every row still recorded


# --------------------------------------------------------------------------- #
def main():
    tests = [(k, v) for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  [PASS] {name}")
        except Exception as exc:  # noqa: BLE001 - report every failure
            failed += 1
            print(f"  [FAIL] {name}: {type(exc).__name__}: {exc}")
    print("RESULT:", "PASS" if not failed else f"FAIL ({failed}/{len(tests)})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
