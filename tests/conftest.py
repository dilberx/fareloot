"""Shared test setup."""

from datetime import UTC, datetime

import time_machine

# The tests use fixed 2026 travel dates, and the store only reads recent prices.
# Without a fixed clock, the seeded prices age out and the alert tests fail.
# Started before collection because some test modules read the clock on import.
_clock = time_machine.travel(datetime(2026, 11, 17, 12, tzinfo=UTC), tick=True)


def pytest_configure(config):
    _clock.start()


def pytest_unconfigure(config):
    _clock.stop()
