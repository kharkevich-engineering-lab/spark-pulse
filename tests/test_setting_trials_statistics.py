"""How often the before-and-after verdict is wrong, and what it can find.

The acceptance test for the verdict: with nothing changed between A and B the
whole verdict (speed, temperature and power together) calls a difference less
than one time in twenty, whatever the noise, a slow drift over the trial, or
readings that go together within a leg. And it says the smallest effect it
finds eight times in ten.
"""

from __future__ import annotations

import math
import random

from spark_pulse.tools import setting_trials as trials

RUNS = 3000
#: Standard error of the difference B minus A, in leg noises.
SE = 1.0 / math.sqrt(2.0)


def _leg_values(rnd, noise, *, effect=0.0, drift=0.0, shared=0.0, rho=0.0, warm=0.0):
    """Eight leg readings around 100.

    ``drift`` a steady change per leg; ``shared`` the share of the noise that
    is one number for the whole leg (the three requests of a leg agree with
    each other more than with another leg: the leg is the unit, so what is
    averaged is the leg's own noise plus a third of each request's); ``rho``
    correlation between neighbouring legs; ``warm`` an exponential approach to
    the working temperature that outlasts the warm-up.
    """
    values, e = [], rnd.gauss(0, noise)
    for i, label in enumerate(trials.MEASURED):
        e = rho * e + math.sqrt(1 - rho * rho) * rnd.gauss(0, noise)
        if shared:
            noise_here = (
                e * math.sqrt(shared)
                + sum(rnd.gauss(0, noise * math.sqrt(1 - shared)) for _ in range(3))
                / 3.0
            )
        else:
            noise_here = e
        level = 1 + drift * (i - 3.5) + warm * math.exp(-i / 2.0)
        level += effect if label == "B" else 0.0
        values.append(100.0 * (level + noise_here))
    return values


def _verdict_calls(rnd, noise, **kind) -> bool:
    """Does one trial with nothing changed call a difference in anything?"""
    legs = []
    series = [_leg_values(rnd, noise, **kind) for _ in range(3)]
    for i, label in enumerate(trials.MEASURED):
        legs.append(
            {
                "label": label,
                "tokens_per_second": series[0][i],
                "temperature_c": series[1][i],
                "power_w": series[2][i],
                "traffic": "quiet",
                "voided": False,
            }
        )
    metrics = trials.verdict_of(legs)["metrics"]
    return any(m["measurable"] for m in metrics.values())


def _false_rate(noise, seed, **kind) -> float:
    rnd = random.Random(seed)
    return sum(_verdict_calls(rnd, noise, **kind) for _ in range(RUNS)) / RUNS


def test_with_nothing_changed_the_whole_verdict_is_wrong_under_one_time_in_twenty():
    for noise in (0.01, 0.02):
        rate = _false_rate(noise, 1)
        # Not zero either: the test has teeth (about 4% is what three
        # figures at 2%, 1% and 1% spend).
        assert 0.015 < rate < 0.05, (noise, rate)


def test_a_slow_drift_over_the_trial_does_not_raise_the_false_calls():
    for noise in (0.01, 0.02):
        # Half a percent a leg: 3.5% from the first leg to the last.
        assert _false_rate(noise, 2, drift=0.005) < 0.05, noise
        assert _false_rate(noise, 3, drift=-0.01) < 0.05, noise
        # Still settling after the warm-up.
        assert _false_rate(noise, 4, warm=0.03) < 0.05, noise


def test_readings_that_go_together_within_a_leg_do_not_raise_the_false_calls():
    for noise in (0.01, 0.02):
        assert _false_rate(noise, 5, shared=0.7) < 0.05, noise
        assert _false_rate(noise, 6, shared=0.7, drift=0.005) < 0.05, noise


def test_legs_that_follow_one_another_do_not_raise_the_false_calls():
    for noise in (0.01, 0.02):
        for rho in (0.5, 0.8, -0.3):
            assert _false_rate(noise, 7, rho=rho) < 0.05, (noise, rho)


def test_it_finds_the_effect_it_says_it_can_eight_times_in_ten(capsys):
    for noise in (0.01, 0.02):
        # The smallest effect found 80% of the time, in percent of the reading.
        effect = trials.DETECT_FACTOR * SE * noise
        rnd = random.Random(8)
        found = 0
        for _ in range(RUNS):
            values = _leg_values(rnd, noise, effect=effect)
            speed = trials._judge(values, 0.02)
            found += speed["measurable"]
        rate = found / RUNS
        with capsys.disabled():
            print(
                f"\nnoise {noise:.0%} between legs: finds a {effect * 100:.1f}% change "
                f"in speed {rate:.0%} of the time"
            )
        assert rate >= 0.80, (noise, rate)


def test_t_critical_matches_the_published_table_for_five_degrees_of_freedom():
    # Two-sided 5%, 2% and 1% points of Student's t at 5 degrees of freedom.
    assert abs(trials.t_critical(0.05) - 2.5706) < 1e-3
    assert abs(trials.t_critical(0.02) - 3.3649) < 1e-3
    assert abs(trials.t_critical(0.01) - 4.0321) < 1e-3


def test_the_size_a_trial_says_it_could_have_found_is_found_at_least_three_times_in_four(
    capsys,
):
    """The printed size is worked out from an upper bound of the noise, so a
    lucky quiet trial does not promise what it cannot find."""
    for noise in (0.01, 0.02):
        rnd = random.Random(11)
        found = covers = 0
        trials_run = 1500
        for _ in range(trials_run):
            seen = trials._judge(_leg_values(rnd, noise), 0.02)
            printed = seen["detectable_percent"] / 100.0
            assert printed >= trials.DETECT_FLOOR  # never a promise of nothing
            # A fresh trial of the same machine, with exactly that effect.
            again = trials._judge(_leg_values(rnd, noise, effect=printed), 0.02)
            found += again["measurable"]
            covers += printed >= trials.DETECT_FACTOR * SE * noise
        with capsys.disabled():
            print(
                f"\nnoise {noise:.0%}: the printed size was found {found / trials_run:.0%} "
                f"of the time, and was enough for the true noise {covers / trials_run:.0%}"
            )
        assert found / trials_run >= 0.75, noise
        # The bound holds where it says it does: about four trials in five.
        assert covers / trials_run >= 0.75, noise


def test_a_trial_with_no_spread_still_quotes_a_floor():
    flat = [100.0] * 8
    assert (
        trials._judge(flat, 0.02)["detectable_percent"]
        >= trials.DETECT_FLOOR * 100 * 0.9
    )
