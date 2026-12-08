"""Every simulated node that reports facts reports where its home is."""

from __future__ import annotations

import pytest

from spark_pulse.mock import profiles


@pytest.mark.parametrize(
    "profile", [p for p in profiles.PROFILES.values() if p.reports_facts], ids=str
)
def test_a_profile_that_reports_facts_reports_a_home_and_tilde_paths(profile):
    facts = profile.facts()
    assert facts.home.startswith("/")
    assert "tilde_paths" in list(facts.capabilities)


def test_the_profiles_do_not_share_a_home():
    assert profiles.WORKSTATION.home != profiles.SPARK.home
