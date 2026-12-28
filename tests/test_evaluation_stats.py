import pytest

from evaluation.stats import accuracy, cohens_kappa, paired_bootstrap


def test_identical_runs_have_a_zero_interval():
    diff, low, high = paired_bootstrap([1, 0, 1, 1], [1, 0, 1, 1])
    assert diff == low == high == 0


def test_consistent_gain_excludes_zero():
    a = [0.0] * 40
    b = [1.0] * 40
    diff, low, _ = paired_bootstrap(a, b)
    assert diff == 1.0 and low > 0


def test_noisy_difference_includes_zero():
    a = [1, 0, 1, 0, 1, 0, 1, 0]
    b = [0, 1, 1, 0, 0, 1, 1, 0]
    _, low, high = paired_bootstrap(a, b)
    assert low < 0 < high


def test_bootstrap_is_deterministic_and_validates_input():
    assert paired_bootstrap([0, 1], [1, 1]) == paired_bootstrap([0, 1], [1, 1])
    with pytest.raises(ValueError):
        paired_bootstrap([1], [1, 2])


def test_agreement_measures():
    assert accuracy(["a", "b"], ["a", "a"]) == 0.5
    assert cohens_kappa(["a", "b", "a", "b"], ["a", "b", "a", "b"]) == 1.0
    assert cohens_kappa(["a", "a", "b", "b"], ["a", "b", "a", "b"]) == 0.0
    assert cohens_kappa(["a", "a"], ["a", "a"]) is None  # undefined: no variation
