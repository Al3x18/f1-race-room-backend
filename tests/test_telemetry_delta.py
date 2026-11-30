from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd

from src.telemetry import Telemetry
from src.telemetry.processing import (
    aligned_distance,
    checkpoint_delta,
    comparison_checkpoints,
    lap_trace,
)


def _telemetry(distances, seconds):
    return pd.DataFrame(
        {
            "Distance": distances,
            "Time": pd.to_timedelta(seconds, unit="s"),
        }
    )


def test_calculate_delta_interpolates_comparison_on_reference_distance():
    reference = _telemetry([0.0, 100.0, 200.0], [0.0, 1.0, 2.0])
    comparison = _telemetry([0.0, 50.0, 100.0], [0.0, 1.5, 3.0])

    delta, returned_reference, returned_comparison = Telemetry._calculate_delta(
        None,
        None,
        reference,
        comparison,
    )

    np.testing.assert_allclose(delta, [0.0, -0.5, -1.0])
    assert returned_reference is reference
    assert returned_comparison is comparison


def test_calculate_delta_ignores_repeated_comparison_distances():
    reference = _telemetry([0.0, 100.0, 200.0], [0.0, 1.0, 2.0])
    comparison = _telemetry(
        [0.0, 50.0, 50.0, 40.0, 100.0],
        [0.0, 1.0, 1.1, 1.2, 2.5],
    )

    delta, _, _ = Telemetry._calculate_delta(None, None, reference, comparison)

    np.testing.assert_allclose(delta, [0.0, 0.0, -0.5])


def test_calculate_delta_changes_sign_when_drivers_are_swapped():
    faster = _telemetry([0.0, 100.0, 200.0], [0.0, 1.0, 2.0])
    slower = _telemetry([0.0, 100.0, 200.0], [0.0, 1.25, 2.5])

    faster_first, _, _ = Telemetry._calculate_delta(None, None, faster, slower)
    slower_first, _, _ = Telemetry._calculate_delta(None, None, slower, faster)

    np.testing.assert_allclose(faster_first, -slower_first)
    assert faster_first[-1] == -0.5
    assert slower_first[-1] == 0.5


def test_calculate_delta_falls_back_when_required_data_is_missing():
    reference = _telemetry([0.0, 100.0], [0.0, 1.0])
    comparison = pd.DataFrame({"Distance": [0.0, 100.0]})

    delta, returned_reference, returned_comparison = Telemetry._calculate_delta(
        None,
        None,
        reference,
        comparison,
    )

    assert delta is None
    assert returned_reference is reference
    assert returned_comparison is comparison


def test_report_aligns_sectors_and_official_gap_symmetrically():
    def trace(splits, distance):
        elapsed = np.r_[0, np.cumsum(splits)]
        lap = SimpleNamespace(LapTime=timedelta(seconds=int(elapsed[-1])))
        for sector, seconds in enumerate(splits, 1):
            setattr(lap, f"Sector{sector}Time", timedelta(seconds=seconds))
        return lap_trace(lap, _telemetry(distance, elapsed))

    first = trace([31, 33, 36], [0, 150, 325, 500])
    second = trace([30, 35, 38], [0, 175, 300, 525])
    checkpoints = comparison_checkpoints(first, second)
    np.testing.assert_allclose(checkpoints, [0, 162.5, 312.5, 512.5])
    np.testing.assert_allclose(aligned_distance(first, checkpoints), checkpoints)
    np.testing.assert_allclose(aligned_distance(second, checkpoints), checkpoints)
    x, delta = checkpoint_delta(first, second, checkpoints)
    np.testing.assert_allclose(delta[np.searchsorted(x, checkpoints)], [0, 1, -1, -3])
    swapped_x, swapped = checkpoint_delta(second, first, comparison_checkpoints(second, first))
    np.testing.assert_array_equal(swapped_x, x)
    np.testing.assert_allclose(swapped, -delta)


def test_report_leaves_unobserved_gap_interval_open():
    first = lap_trace(None, _telemetry([0, 10, 20, 130, 140, 150], [0, .2, .4, 3, 3.2, 3.4]))
    second = lap_trace(None, _telemetry([0, 10, 20, 130, 140, 150], [0, .2, .4, 3, 3.2, 3.4]))
    x, delta = checkpoint_delta(first, second, comparison_checkpoints(first, second))
    assert np.isnan(delta[np.where(x == 75)[0][0]])
    assert delta[np.where(x == 20)[0][0]] == 0
