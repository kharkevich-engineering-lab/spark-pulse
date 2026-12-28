"""The simulated report's wobble is the same for the same run and position."""

from spark_pulse.mock import benchmarking


def test_noise_repeats_for_the_same_position_and_stays_small():
    benchmarking._reports.clear()
    first = [benchmarking._noise("d1", "r") for _ in range(5)]
    benchmarking._reports.clear()
    again = [benchmarking._noise("d1", "r") for _ in range(5)]
    assert first == again
    assert all(0.97 <= n <= 1.03 for n in first)
    assert len(set(first)) > 1
