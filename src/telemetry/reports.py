"""Render the single-driver and comparison reports as vector PDFs."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from fastf1.exceptions import DataNotLoadedError
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.offsetbox import AnnotationBbox, HPacker, TextArea
from matplotlib.patches import FancyBboxPatch
from matplotlib.ticker import MaxNLocator, MultipleLocator, StrMethodFormatter
from matplotlib.transforms import Bbox

from src.telemetry.processing import (
    aligned_distance,
    checkpoint_delta,
    comparison_checkpoints,
    dropout_intervals,
    format_lap_time,
    interpolate_samples,
    lap_trace,
)

BACKGROUND = "#0f1420"
PANEL = "#171f2d"
ALT_PANEL = "#1b2637"
GRID = "#394859"
TEXT = "#f4f7fb"
MUTED = "#afbed1"
COLORS = ("#69e8d0", "#ffbf79")
LINESTYLES = ("-", (0, (5, 2)))


def _plot_line(axis, x, y, **kwargs):
    line, = axis.plot(x, y, **kwargs)
    line.get_path().should_simplify = False
    return line


def _plot_samples(x, values, max_points, discrete=False):
    """Retain extrema in continuous channels and every discrete transition."""
    if discrete:
        changes = np.flatnonzero(values[:-1] != values[1:])
        indices = np.unique(np.r_[0, changes + 1, len(x) - 1])
        return x[indices], values[indices]
    if max_points < 2 or len(x) <= max_points:
        return x, values

    indices = [0, len(x) - 1]
    missing = np.isnan(values)
    boundaries = np.flatnonzero(missing[:-1] != missing[1:])
    indices.extend(boundaries)
    indices.extend(boundaries + 1)
    for bucket in np.array_split(np.arange(len(x)), max_points // 2):
        valid = bucket[~missing[bucket]]
        if valid.size:
            indices.extend([valid[np.argmin(values[valid])], valid[np.argmax(values[valid])]])
    indices = np.unique(indices)
    return x[indices], values[indices]


def _speed_extrema(distance, speed):
    """Select prominent native-sample peaks and troughs spaced for labelling."""
    candidates = []
    for direction in (1, -1):
        signed = direction * speed
        left = np.searchsorted(distance, distance - 85)
        right = np.searchsorted(distance, distance + 85, side="right")
        wide_left = np.searchsorted(distance, distance - 420)
        wide_right = np.searchsorted(distance, distance + 420, side="right")
        for i in np.flatnonzero(np.isfinite(speed)):
            if signed[i] < np.nanmax(signed[left[i]:right[i]]):
                continue
            before = signed[wide_left[i]:i]
            after = signed[i + 1:wide_right[i]]
            before, after = before[np.isfinite(before)], after[np.isfinite(after)]
            if not len(before) or not len(after):
                continue
            prominence = signed[i] - max(before.min(), after.min())
            if prominence >= 7:
                candidates.append((prominence, i, direction))

    return [
        (np.inf, int(np.nanargmax(speed)), 1),
        (np.inf, int(np.nanargmin(speed)), -1),
        *candidates,
    ]


def _speed_label_slot(axis, point, direction, width, occupied):
    """Find room for a label in page points while leaving the data marker fixed."""
    scale = 72 / axis.figure.dpi
    plot = Bbox.from_extents(*(axis.bbox.extents * scale)).padded(-3)
    x, y = axis.transData.transform(point) * scale
    half_width, half_height = width / 2, 7
    for rise in (14, 29, 44):
        for shift in (0, -16, 16):
            cx = np.clip(x + shift, plot.x0 + half_width, plot.x1 - half_width)
            cy = y + rise * direction
            box = Bbox.from_bounds(cx - half_width, cy - half_height, width, 2 * half_height)
            if (plot.contains(box.x0, box.y0) and plot.contains(box.x1, box.y1)
                    and not any(box.padded(2).overlaps(used) for used in occupied)):
                occupied.append(box)
                return cx - x, cy - y
    return None


def _project_corners(session, laps, traces, checkpoints):
    """Project annotated corner positions onto the selected laps' distance axis."""
    try:
        circuit = session.get_circuit_info()
        corners = circuit.corners
        if corners.empty or not {"X", "Y", "Number"} <= set(corners):
            return []
    except Exception:
        return []  # Circuit metadata or GPS can be unavailable for some sessions.

    projections = {index: [] for index in range(len(corners))}
    for lap, trace in zip(laps, traces):
        try:
            pos = lap.get_pos_data()
            seconds = (pos["SessionTime"] - lap.LapStartTime).dt.total_seconds().to_numpy()
            xy = pos[["X", "Y"]].to_numpy(dtype=float)
        except (AttributeError, DataNotLoadedError, KeyError, ValueError):
            continue
        locations = interpolate_samples(
            seconds, trace.seconds, aligned_distance(trace, checkpoints), trace.seconds,
        )
        start = xy[:-1]
        vectors = xy[1:] - start
        lengths = np.einsum("ij,ij->i", vectors, vectors)
        valid = (
            (lengths > 0) & np.isfinite(lengths)
            & np.isfinite(locations[:-1]) & np.isfinite(locations[1:])
            & (np.diff(seconds) > 0) & (np.diff(seconds) <= 1.0)
        )
        if not valid.any():
            continue
        start, vectors, lengths = start[valid], vectors[valid], lengths[valid]
        start_m, end_m = locations[:-1][valid], locations[1:][valid]
        for i, corner in enumerate(corners[["X", "Y"]].to_numpy(dtype=float)):
            fractions = (np.einsum("ij,ij->i", corner - start, vectors) / lengths).clip(0, 1)
            offsets = corner - (start + vectors * fractions[:, None])
            error = np.einsum("ij,ij->i", offsets, offsets)
            if np.isfinite(error).any():
                closest = np.nanargmin(error)
                if error[closest] <= 1_000**2:  # FastF1 X/Y are expressed in tenths of a metre.
                    projections[i].append(start_m[closest] + fractions[closest]
                                          * (end_m[closest] - start_m[closest]))
    markers = []
    for i, (_, corner) in enumerate(corners.iterrows()):
        number = corner["Number"]
        if projections[i] and np.isfinite(number):
            letter = corner.get("Letter")
            suffix = letter.strip() if isinstance(letter, str) else ""
            markers.append((float(np.mean(projections[i])), f"T{int(number)}{suffix}"))
    return sorted(markers)


class TelemetryReportBuilder:
    """Draw native telemetry samples on a common lap-distance axis."""

    def __init__(self, year: int, track_name: str, session: str, driver_name: str,
                 max_plot_points: int) -> None:
        self.year = year
        self.track_name = track_name
        self.session = session
        self.driver_name = driver_name
        self.max_plot_points = max_plot_points

    def build_fastest_lap_plot(self, session, telemetry, fastest_lap,
                               output_path: str | None = None) -> str:
        filename = f"{self.driver_name}_{self.session}_{self.track_name}_{self.year}.pdf"
        return self._build(session, [self.driver_name], [fastest_lap], [telemetry],
                           output_path, filename)

    def build_comparison_plot(self, session, driver_a, driver_b, lap_a, lap_b,
                              telemetry_a, telemetry_b, output_path: str | None = None) -> str:
        filename = f"{driver_a}_{driver_b}_{self.session}_{self.track_name}_{self.year}_comparison.pdf"
        return self._build(session, [driver_a, driver_b], [lap_a, lap_b],
                           [telemetry_a, telemetry_b], output_path, filename)

    def _build(self, session, drivers, laps, telemetry, output_path, filename):
        traces = [lap_trace(lap, frame) for lap, frame in zip(laps, telemetry)]
        comparison = len(traces) == 2
        checkpoints = comparison_checkpoints(*traces) if comparison else traces[0].checkpoints
        distances = [aligned_distance(trace, checkpoints) for trace in traces]
        corners = _project_corners(session, laps, traces, checkpoints)

        figure = Figure(figsize=(15.5, 11.7 if comparison else 10.1), facecolor=BACKGROUND)
        names = ["speed", "corners", *(["gap"] if comparison else []), "throttle", "gear", "brake"]
        heights = [0.70, 4.8, 0.52, *([1.45] if comparison else []), 1.2, 1.2, 1.05]
        grid = figure.add_gridspec(len(heights), 1, height_ratios=heights,
                                   left=0.073, right=0.969, top=0.821, bottom=0.084, hspace=0.16)
        sectors = figure.add_subplot(grid[0])
        axes = {name: figure.add_subplot(grid[i], sharex=sectors) for i, name in enumerate(names, 1)}
        sectors.set_xlim(0, checkpoints[-1])
        self._header(figure, session, drivers, laps, traces)
        self._sector_strip(sectors, checkpoints, drivers, laps)
        self._corner_strip(axes["corners"], corners, checkpoints[-1])

        for name, axis in axes.items():
            if name == "corners":
                continue
            self._style_axis(axis, checkpoints)
            axis.tick_params(labelbottom=name == "brake")
        axes["brake"].set_xlabel("Aligned lap distance (m)" if comparison else "Lap distance (m)",
                                 color=MUTED, labelpad=7)

        channels = [
            ("speed", "Speed", "Speed (km/h)", None, None),
            ("throttle", "Throttle", "Throttle (%)", (-7, 107), [0, 50, 100]),
            ("gear", "nGear", "Gear", (-0.3, 8.4), [0, 2, 4, 6, 8]),
            ("brake", "Brake", "Brake", (-0.18, 1.18), [0, 1]),
        ]
        for name, column, label, limits, ticks in channels:
            self._channel(axes[name], traces, distances, drivers, column, label, limits, ticks)
        axes["brake"].set_yticklabels(["Off", "On"])
        self._annotate_speed(axes["speed"], traces, distances, drivers)
        if comparison:
            self._gap(axes["gap"], traces, checkpoints)

        alignment = ("Official timing at sector boundaries and the finish. Distance and gap between timing lines are estimated."
                     if len(checkpoints) == 4 and comparison else
                     "Distance is estimated from speed. Comparison uses lap endpoints when sector alignment is unavailable."
                     if comparison else "Distance is estimated from speed. Sector times come from official timing.")
        details = ["Speed labels in km/h and in driver order", "Brake shows on/off"]
        if comparison:
            details.insert(1, f"Gap > 0 means {drivers[0]} is behind")
        if corners:
            details.append("Corner positions are approximate")
        figure.text(0.073, 0.03, alignment, color=MUTED, size=8.5)
        figure.text(0.073, 0.015, "  /  ".join(details), color=MUTED, size=8.5)
        path = Path(output_path) if output_path else Path("telemetry_files") / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        figure.savefig(path, format="pdf", facecolor=BACKGROUND,
                       metadata={"Title": f"{' vs '.join(drivers)} | {self.track_name} {self.year}"})
        return str(path)

    def _header(self, figure, session, drivers, laps, traces):
        event_name = getattr(getattr(session, "event", None), "EventName", self.track_name)
        session_name = getattr(session, "name", self.session)
        comparison = len(drivers) == 2
        figure.add_artist(Line2D([0.073, 0.969], [0.945, 0.945], transform=figure.transFigure,
                                 color=GRID, lw=1))
        figure.add_artist(Line2D([0.073, 0.135], [0.945, 0.945], transform=figure.transFigure,
                                 color=COLORS[0], lw=2))
        figure.text(0.073, 0.961, "F1 RACE ROOM", color=TEXT, size=10, weight="bold")
        figure.text(0.969, 0.961, f"{self.year}  /  {session_name}", color=MUTED,
                    size=10, family="monospace", ha="right")

        title = "FASTEST LAP COMPARISON" if comparison else "FASTEST LAP TELEMETRY"
        figure.text(0.073, 0.914, title, color=COLORS[0], size=10, weight="bold")
        title_size = min(32, (790 if comparison else 950) / max(len(event_name), 1))
        figure.text(0.073, 0.862, event_name, color=TEXT, size=title_size, weight="bold")

        card_width = 0.153 if comparison else 0.144
        gap_width = 0.118 if comparison else 0
        right = 0.969
        summary_width = len(drivers) * card_width + gap_width
        summary_left = right - summary_width
        figure.add_artist(FancyBboxPatch(
            (summary_left, 0.848), summary_width, 0.078, transform=figure.transFigure,
            boxstyle="round,pad=0.005,rounding_size=0.007", facecolor=PANEL,
            edgecolor=GRID, linewidth=0.8,
        ))

        if comparison:
            gap_left = summary_left + card_width
            gap_right = gap_left + gap_width
            for divider in (gap_left, gap_right):
                figure.add_artist(Line2D([divider, divider], [0.856, 0.918],
                                         transform=figure.transFigure, color=GRID, lw=0.8))
            gap_center = (gap_left + gap_right) / 2
            lap_times = [getattr(lap, "LapTime", None) for lap in laps]
            gap_label = "N/A"
            if all(format_lap_time(value) != "N/A" for value in lap_times):
                difference = round((lap_times[0] - lap_times[1]).total_seconds(), 3)
                gap_label = f"{difference:+.3f} s" if difference else "0.000 s"
            figure.text(gap_center, 0.908, f"LAP GAP  /  {drivers[0]} - {drivers[1]}",
                        color=MUTED, size=7.5, weight="bold", ha="center", va="center")
            figure.text(gap_center, 0.866, gap_label, color=TEXT, size=16, weight="bold",
                        family="monospace", ha="center")

        for i, (driver, lap, trace) in enumerate(zip(drivers, laps, traces)):
            left = summary_left + i * (card_width + gap_width)
            figure.add_artist(Line2D([left + 0.009, left + 0.027], [0.908, 0.908],
                                     transform=figure.transFigure, color=COLORS[i],
                                     ls=LINESTYLES[i], lw=1.8))
            figure.text(left + 0.033, 0.908, driver, color=COLORS[i], size=10,
                        weight="bold", va="center")
            speed = self._channel_values(trace, "Speed")
            if np.isfinite(speed).any():
                figure.text(left + card_width - 0.008, 0.908, f"{np.nanmax(speed):.0f} km/h",
                            color=MUTED, size=7.5, ha="right", va="center")
            figure.text(left + 0.009, 0.866, format_lap_time(getattr(lap, "LapTime", None)),
                        color=TEXT, size=20, weight="bold", family="monospace")

    @staticmethod
    def _sector_strip(axis, checkpoints, drivers, laps):
        axis.set_axis_off()
        axis.set_ylim(0, 1)
        if len(checkpoints) != 4:
            axis.text(0.5, 0.5, "Sector alignment unavailable", transform=axis.transAxes,
                      ha="center", va="center", color=MUTED, size=10)
            return
        for i, (start, end) in enumerate(zip(checkpoints[:-1], checkpoints[1:]), 1):
            axis.axvspan(start, end, color=ALT_PANEL if i % 2 else PANEL)
            middle = (start + end) / 2
            times = [getattr(lap, f"Sector{i}Time").total_seconds() for lap in laps]
            heading = f"SECTOR {i}"
            leader_color = GRID
            if len(times) == 2:
                difference = round(times[0] - times[1], 3)
                if difference:
                    leader = int(difference > 0)
                    heading += f"   /   {drivers[leader]} -{abs(difference):.3f}s"
                    leader_color = COLORS[leader]
            axis.hlines(0, start, end, color=leader_color, linewidth=1, alpha=0.75)
            axis.text(middle, 0.70, heading, color=MUTED, ha="center", va="center",
                      size=9, weight="bold")
            for j, (driver, elapsed) in enumerate(zip(drivers, times)):
                fraction = (j + 1) / (len(laps) + 1)
                axis.text(start + (end - start) * fraction, 0.25, f"{driver}  {elapsed:.3f}s",
                          color=COLORS[j], ha="center", va="center", size=9, family="monospace")
        for boundary in checkpoints[1:-1]:
            axis.axvline(boundary, color=GRID, lw=1.1)

    @staticmethod
    def _corner_strip(axis, corners, lap_length):
        axis.set_axis_off()
        if not corners:
            axis.text(0.02, 0.5, "Corner markers unavailable", transform=axis.transAxes,
                      color=MUTED, va="center", size=8)
            return
        ends = [-np.inf, -np.inf, -np.inf]
        for position, label in corners:
            lane = next((i for i, end in enumerate(ends) if position >= end), int(np.argmin(ends)))
            x = max(position, ends[lane])
            ends[lane] = x + 0.018 * lap_length
            y = (0.16, 0.45, 0.74)[lane]
            axis.plot([position, x], [1, y + 0.14], color=GRID, lw=0.65)
            axis.text(x, y, label, color=MUTED, family="monospace", size=8,
                      va="center", ha="center")
        axis.set_ylim(0, 1)

    @staticmethod
    def _style_axis(axis, checkpoints):
        axis.set_facecolor(PANEL)
        for i, (start, end) in enumerate(zip(checkpoints[:-1], checkpoints[1:])):
            if i % 2 == 0:
                axis.axvspan(start, end, color=ALT_PANEL, zorder=0)
        for boundary in checkpoints[1:-1]:
            axis.axvline(boundary, color=MUTED, ls=(0, (3, 4)), lw=0.85, alpha=0.65)
        axis.xaxis.set_major_locator(MultipleLocator(500))
        axis.xaxis.set_minor_locator(MultipleLocator(100))
        axis.xaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
        axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
        axis.tick_params(which="both", color=GRID, labelcolor=MUTED, labelsize=9)
        axis.set_axisbelow(True)
        axis.grid(which="major", color=GRID, lw=0.58, alpha=0.82)
        axis.grid(which="minor", axis="x", color=GRID, lw=0.32, alpha=0.53)
        for spine in axis.spines.values():
            spine.set_color(GRID)

    def _channel(self, axis, traces, distances, drivers, column, label, limits, ticks):
        axis.set_ylabel(label, color=TEXT, fontsize=10)
        if limits is not None:
            axis.set_ylim(*limits)
        if ticks is not None:
            axis.set_yticks(ticks)
        discrete = column in {"nGear", "Brake"}
        missing = []
        for i, (trace, distance) in enumerate(zip(traces, distances)):
            values = self._channel_values(trace, column)
            if not np.isfinite(values).any():
                missing.append(drivers[i])
                continue
            breaks = dropout_intervals(trace.seconds)
            with_gaps = np.insert(distance, breaks + 1, (distance[breaks] + distance[breaks + 1]) / 2)
            values = np.insert(values, breaks + 1, np.nan)
            x, y = _plot_samples(with_gaps, values, self.max_plot_points, discrete)
            _plot_line(axis, x, y, color=COLORS[i], ls=LINESTYLES[i],
                       lw=1.6 if i == 0 else 1.3, drawstyle="steps-post" if discrete else "default")
        if missing:
            axis.text(0.985, 0.86, f"Unavailable: {', '.join(missing)}", transform=axis.transAxes,
                      color=MUTED, size=8, ha="right", va="top")

    @staticmethod
    def _channel_values(trace, column):
        if column in trace.samples:
            values = trace.samples[column].to_numpy(dtype=float, na_value=np.nan)
            limits = {"Throttle": (0, 100), "Brake": (0, 1), "nGear": (0, 8)}
            if column in limits:
                lo, hi = limits[column]
                values = np.where((values >= lo) & (values <= hi), values, np.nan)
            if column in {"Brake", "nGear"}:
                values = np.where(values == np.floor(values), values, np.nan)
            return values
        return np.full(len(trace.seconds), np.nan)

    def _annotate_speed(self, axis, traces, distances, drivers):
        speeds = [self._channel_values(trace, "Speed") for trace in traces]
        finite = np.concatenate(speeds)
        finite = finite[np.isfinite(finite)]
        if not len(finite):
            return
        axis.set_ylim(finite.min() - 44, finite.max() + 46)
        axis.yaxis.set_major_locator(MultipleLocator(50))
        candidates = []
        for i, (distance, speed) in enumerate(zip(distances, speeds)):
            if np.isfinite(speed).any():
                candidates.extend((score, distance[j], speed[j], direction, i)
                                  for score, j, direction in _speed_extrema(distance, speed))
        occupied = []
        chosen = []
        for _, x, sample, direction, driver in sorted(
            candidates, key=lambda point: (-point[0], -point[2] * point[3]),
        ):
            if any(abs(x - other_x) < 110 and direction == other_sign
                   for other_x, other_sign in chosen):
                continue
            values = [interpolate_samples(np.array([x]), distance, speed, trace.seconds)[0]
                      for distance, speed, trace in zip(distances, speeds, traces)]
            values[driver] = sample
            labels = [f"{value:.0f}" if np.isfinite(value) else "N/A" for value in values]
            visible = [v for v in values if np.isfinite(v)]
            y = max(visible) if direction > 0 else min(visible)
            width = 10 + 5 * sum(map(len, labels)) + (11 if len(drivers) == 2 else 0)
            offset = _speed_label_slot(axis, (x, y), direction, width, occupied)
            if offset is None:
                continue
            chosen.append((x, direction))
            anchor_shift = (axis.transData.transform((x, y))[1]
                            - axis.transData.transform((x, sample))[1]) * 72 / axis.figure.dpi

            parts = []
            for i, label in enumerate(labels):
                if i:
                    parts.append(TextArea("/", textprops={"color": MUTED, "size": 7.5}))
                parts.append(TextArea(label, textprops={
                    "color": COLORS[i], "size": 8.2, "family": "monospace", "weight": "bold",
                }))
            box = AnnotationBbox(
                HPacker(children=parts, align="center", pad=0, sep=3), (x, sample),
                xybox=(offset[0], offset[1] + anchor_shift), boxcoords="offset points",
                pad=0.25, zorder=5,
                bboxprops={"boxstyle": "round,pad=0.29", "fc": BACKGROUND,
                           "ec": GRID, "lw": 0.65},
                arrowprops={"arrowstyle": "-", "color": MUTED, "lw": 0.55, "alpha": 0.75},
            )
            axis.add_artist(box)
            axis.scatter([x], [sample], color=COLORS[driver], s=14, zorder=4)
            if len(chosen) >= 21:
                break

    def _gap(self, axis, traces, checkpoints):
        x, delta = checkpoint_delta(*traces, checkpoints)
        axis.set_ylabel("Gap (s)", color=TEXT, fontsize=10)
        axis.axhline(0, color=MUTED, linewidth=0.8, alpha=0.8)
        # Keep all timing checkpoints on the curve even at low plot budgets.
        _plot_line(axis, x, delta, color=COLORS[0], lw=1.45)
        values = delta[np.searchsorted(x, checkpoints)]
        axis.scatter(checkpoints, values, c=COLORS[0], s=17, zorder=4, clip_on=False)
        for distance, value in zip(checkpoints[1:], values[1:]):
            axis.annotate(f"{value:+.3f}", (distance, value), xytext=(-5, 5),
                          textcoords="offset points", ha="right", color=TEXT, fontsize=8,
                          bbox={"fc": PANEL, "ec": "none", "alpha": 0.92, "pad": 1})
        axis.margins(y=0.24)
