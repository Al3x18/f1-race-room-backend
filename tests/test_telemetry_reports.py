from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from matplotlib.figure import Figure
from matplotlib.offsetbox import AnnotationBbox
from matplotlib.patches import FancyBboxPatch

from src.telemetry.processing import format_lap_time, lap_trace
from src.telemetry.reports import TelemetryReportBuilder, _plot_samples


class FakeSession:
    @staticmethod
    def get_circuit_info():
        return SimpleNamespace(corners=pd.DataFrame())


def _lap(lap_time):
    return SimpleNamespace(
        LapTime=pd.to_timedelta(lap_time, unit="s"),
        Sector1Time=pd.to_timedelta(30, unit="s"),
        Sector2Time=pd.to_timedelta(35, unit="s"),
        Sector3Time=pd.to_timedelta(lap_time - 65, unit="s"),
        Team="Test Team",
        Compound="SOFT",
        TyreLife=3,
        IsPersonalBest=True,
    )


def _telemetry(lap_time):
    return pd.DataFrame(
        {
            "Distance": [0.0, 1000.0, 2000.0, 3000.0],
            "Time": pd.to_timedelta(
                [0.0, lap_time / 3, 2 * lap_time / 3, lap_time],
                unit="s",
            ),
            "Speed": [100.0, 250.0, 180.0, 100.0],
            "Throttle": [50.0, 100.0, 75.0, 40.0],
            "nGear": [3, 6, 5, 3],
            "Brake": [False, False, True, True],
        }
    )


def _builder():
    return TelemetryReportBuilder(
        year=2026,
        track_name="Test Track",
        session="Q",
        driver_name="AAA",
        max_plot_points=1200,
    )


def test_format_lap_time_preserves_gap_sign_when_drivers_are_swapped():
    antonelli = pd.to_timedelta(104.361, unit="s")
    hamilton = pd.to_timedelta(104.895, unit="s")

    assert format_lap_time(antonelli - hamilton) == "-0:00.534"
    assert format_lap_time(hamilton - antonelli) == "0:00.534"


def test_format_lap_time_does_not_wrap_negative_gap_to_previous_minute():
    gap = pd.to_timedelta(-0.534, unit="s")

    assert format_lap_time(gap) != "-1:59.466"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (10.0, "0:10.000"),
        (-10.0, "-0:10.000"),
        (59.999, "0:59.999"),
        (-59.999, "-0:59.999"),
        (70.250, "1:10.250"),
        (-70.250, "-1:10.250"),
        (600.0, "10:00.000"),
        (-600.0, "-10:00.000"),
    ],
)
def test_format_lap_time_supports_large_positive_and_negative_gaps(seconds, expected):
    assert format_lap_time(pd.to_timedelta(seconds, unit="s")) == expected


def test_single_report_builder_creates_pdf(tmp_path):
    output_path = tmp_path / "single.pdf"

    result = _builder().build_fastest_lap_plot(
        FakeSession(),
        _telemetry(90.0),
        _lap(90.0),
        str(output_path),
    )

    assert result == str(output_path)
    assert output_path.read_bytes().startswith(b"%PDF-")


def test_comparison_report_builder_creates_pdf(tmp_path):
    output_path = tmp_path / "comparison.pdf"

    result = _builder().build_comparison_plot(
        FakeSession(),
        "AAA",
        "BBB",
        _lap(90.0),
        _lap(91.0),
        _telemetry(90.0),
        _telemetry(91.0),
        str(output_path),
    )

    assert result == str(output_path)
    assert output_path.read_bytes().startswith(b"%PDF-")


def test_plot_sampling_keeps_speed_extrema_and_discrete_transitions():
    distances = np.arange(12)
    speed = np.array([100, 101, 198, 90, 102, 101, 100, 102, 220, 89, 105, 105])
    _, plotted_speed = _plot_samples(distances, speed, max_points=4)
    assert {90, 198, 89, 220} <= set(plotted_speed)

    brake = np.array([0, 0, 1, 0, 0, 0, 0, 0, 1, 1, 0, 0])
    x, values = _plot_samples(distances, brake, max_points=4, discrete=True)
    np.testing.assert_array_equal(x, [0, 2, 3, 8, 10, 11])
    np.testing.assert_array_equal(values, [0, 1, 0, 1, 0, 0])


def test_comparison_labels_strongest_extrema_when_drivers_share_a_peak():
    first = lap_trace(_lap(90), _telemetry(90))
    second = lap_trace(_lap(91), _telemetry(91).assign(Speed=[105, 265, 180, 95]))
    axis = Figure(figsize=(10, 4)).add_subplot()
    axis.set_xlim(0, 3000)

    _builder()._annotate_speed(axis, [first, second], [first.distance, second.distance], ["AAA", "BBB"])

    markers = [label.xy for label in axis.artists if isinstance(label, AnnotationBbox)]
    assert (1000, 265) in markers
    assert (3000, 95) in markers
    assert (1000, 250) not in markers


@pytest.mark.parametrize(("first", "second", "gap"), [
    (90.425, 90, "+0.425 s"),
    (90, 90.425, "-0.425 s"),
    (90, 90, "0.000 s"),
])
def test_comparison_header_shows_signed_lap_gap_in_one_panel(first, second, gap):
    laps = [_lap(first), _lap(second)]
    traces = [lap_trace(lap, _telemetry(seconds)) for lap, seconds in zip(laps, (first, second))]
    figure = Figure()

    _builder()._header(figure, FakeSession(), ["AAA", "BBB"], laps, traces)

    assert {gap, "LAP GAP  /  AAA - BBB"} <= {text.get_text() for text in figure.texts}
    assert sum(isinstance(artist, FancyBboxPatch) for artist in figure.artists) == 1
