"""The chaos run's wait loop, driven by a fake clock so no test has to sleep."""

from harness.chaos import wait_until


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


def test_returns_as_soon_as_the_check_passes():
    clock = FakeClock()
    answers = iter([["3 units are still reserved"], ["1 reservations are still open"], []])

    passed, elapsed, problems = wait_until(lambda: next(answers), 360, 5, clock.sleep, clock)

    assert (passed, elapsed, problems) == (True, 10.0, [])


def test_gives_up_at_the_deadline_with_the_last_problems():
    clock = FakeClock()

    passed, elapsed, problems = wait_until(
        lambda: ["2 orders are still PAID"], 30, 5, clock.sleep, clock
    )

    assert not passed
    assert elapsed == 30.0
    assert problems == ["2 orders are still PAID"]


def test_passing_on_the_first_try_does_not_wait():
    clock = FakeClock()
    assert wait_until(lambda: [], 360, 5, clock.sleep, clock) == (True, 0.0, [])
