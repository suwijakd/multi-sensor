"""Monotonic 64-bit device time from the firmware's 32-bit ``t_us`` counter.

The ESP32-C3 firmware stamps each row with Arduino ``micros()`` (uint32), which
wraps every 2**32 us (~71.6 min). Treating it as monotonic breaks the time axis
of any longer session. :class:`DeviceClock` unwraps the raw stream sample by
sample into a 64-bit microsecond count that keeps increasing across rollovers;
:func:`unwrap_us` does the same for a whole column.

The CSV keeps the raw ``t_us``; tools rebuild the unwrapped time on the fly.

Rules (the firmware's ``seq`` is a uint32 that increments every tick, even when a
row is dropped on USB, and restarts at 0 on boot):

* A step forward of less than 2**31 us (35.8 min) between adjacent rows is
  normal progress; a rollover is just such a step taken modulo 2**32.
* A **device reset** is reported instead of being silently unwrapped when
  ``seq`` stalls or goes backwards, when ``t_us`` goes backwards, or when the time
  step is implausibly long for the number of ticks ``seq`` says have passed
  (more than ``max_us_per_tick`` per tick). With ``on_reset="raise"`` that is a
  :class:`DeviceResetError`; with ``on_reset="splice"`` the clock keeps the axis
  monotonic by advancing one typical sample period and counts the reset.

Without ``seq`` only rollovers and backwards jumps can be told apart: a reset
after 35.8 min of uptime looks like a forward jump and cannot be detected.
"""

UINT32 = 1 << 32
HALF = 1 << 31
DEFAULT_MAX_US_PER_TICK = 1_000_000  # 1 s per sample: generous for a 100 Hz logger


class DeviceResetError(ValueError):
    """The raw counters show a device reset or an out-of-order row."""

    def __init__(self, message, index=None):
        super().__init__(message)
        self.index = index


def _uint32(value, name):
    try:
        iv = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name}={value!r} is not a uint32 integer") from None
    if iv != value or not 0 <= iv < UINT32:
        raise ValueError(f"{name}={value!r} is not a uint32 integer")
    return iv


class DeviceClock:
    """Incremental unwrapper: feed raw rows in order, get 64-bit microseconds.

    The first sample maps to its own raw value, so ``unwrapped - first`` is the
    elapsed device time. ``wraps`` counts rollovers seen and ``resets`` counts
    resets spliced over (``on_reset="splice"``).
    """

    def __init__(self, on_reset="raise", max_us_per_tick=DEFAULT_MAX_US_PER_TICK):
        if on_reset not in ("raise", "splice"):
            raise ValueError("on_reset must be 'raise' or 'splice'")
        self.on_reset = on_reset
        self.max_us_per_tick = max_us_per_tick
        self.first_us = None      # unwrapped time of the first sample
        self.unwrapped_us = None  # unwrapped time of the latest sample
        self.prev_raw = None
        self.prev_seq = None
        self.last_step = 0        # latest normal step (us), used to splice resets
        self.wraps = 0
        self.resets = 0
        self.count = 0

    def update(self, t_us, seq=None):
        """Add one sample and return its unwrapped time in microseconds."""
        raw = _uint32(t_us, "t_us")
        sq = None if seq is None else _uint32(seq, "seq")
        index = self.count
        self.count += 1

        if self.prev_raw is None:
            self.first_us = self.unwrapped_us = raw
            self.prev_raw, self.prev_seq = raw, sq
            return raw

        step = (raw - self.prev_raw) % UINT32
        reason = None
        if sq is not None and self.prev_seq is not None:
            ticks = (sq - self.prev_seq) % UINT32
            if ticks == 0 or ticks >= HALF:
                reason = f"seq went {self.prev_seq} -> {sq}"
            elif step >= HALF:
                reason = f"t_us went back {self.prev_raw} -> {raw}"
            elif step > ticks * self.max_us_per_tick:
                reason = (f"t_us jumped {step / 1e6:.1f} s over {ticks} tick(s) "
                          f"({self.prev_raw} -> {raw})")
        elif step >= HALF:
            reason = f"t_us went back {self.prev_raw} -> {raw}"

        if reason is not None:
            if self.on_reset == "raise":
                raise DeviceResetError(
                    f"device reset or out-of-order row at sample {index}: {reason}", index)
            self.resets += 1
            step = self.last_step  # unknown real gap: keep the axis monotonic
        else:
            if raw < self.prev_raw:
                self.wraps += 1
            self.last_step = step

        self.unwrapped_us += step
        self.prev_raw, self.prev_seq = raw, sq
        return self.unwrapped_us

    def elapsed_s(self):
        """Seconds of device time since the first sample (None before any)."""
        if self.unwrapped_us is None:
            return None
        return (self.unwrapped_us - self.first_us) / 1e6


def unwrap_us(t_us, seq=None, on_reset="raise", max_us_per_tick=DEFAULT_MAX_US_PER_TICK):
    """Unwrap a whole raw ``t_us`` column (with its ``seq`` column, if given).

    Returns a list of Python ints (64-bit microseconds); wrap it in
    ``numpy.asarray(..., dtype=np.int64)`` as needed. Raises
    :class:`DeviceResetError` (with ``.index`` = row position) on a reset unless
    ``on_reset="splice"``.
    """
    clock = DeviceClock(on_reset=on_reset, max_us_per_tick=max_us_per_tick)
    if seq is None:
        return [clock.update(t) for t in t_us]
    t_us, seq = list(t_us), list(seq)
    if len(t_us) != len(seq):
        raise ValueError("t_us and seq must have the same length")
    return [clock.update(t, s) for t, s in zip(t_us, seq)]
