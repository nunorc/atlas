"""Server-side trend plotting to PNG, cached in memory."""

from __future__ import annotations

import io
import uuid
from collections import OrderedDict
from datetime import datetime, timezone

# Keep only the most recent charts.
_MAX_CACHED = 50
_cache: "OrderedDict[str, bytes]" = OrderedDict()

# Theme (matches atlas/web/index.html :root variables).
_BG = "#1d2835"
_PANEL = "#28292b"
_TEXT = "#e8ecf1"
_MUTED = "#98a4b3"
_GRID = "#3a4655"
_EVENT = "#ffb454"  # amber: vertical event markers
_COLORS = ["#3cd2a5", "#5fa8ff", "#b48cff", "#ff6060", "#8cffd1", "#5fe0bb"]


def store(png: bytes) -> str:
    """Cache PNG bytes and return a short id used in the ``plots/<id>.png`` URL."""
    plot_id = uuid.uuid4().hex
    _cache[plot_id] = png
    while len(_cache) > _MAX_CACHED:
        _cache.popitem(last=False)
    return plot_id


def fetch(plot_id: str) -> bytes | None:
    """Return cached PNG bytes for ``plot_id``, or ``None`` if unknown/expired."""
    png = _cache.get(plot_id)
    if png is not None:
        _cache.move_to_end(plot_id)
    return png


# pylint: disable-next=too-many-locals
def render_trend(
    series: list[tuple[str, list[tuple[int, float]]]],
    *,
    title: str,
    y_label: str | None = None,
    x_label: str = "Time (UTC)",
    events: list[tuple[int, str]] | None = None,
) -> bytes:
    """Render numeric time series (and optional event markers) to PNG bytes."""
    # Lazy import keeps importing this module cheap.
    # pylint: disable=import-outside-toplevel
    import matplotlib.dates as mdates
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    # pylint: enable=import-outside-toplevel
    fig = Figure(figsize=(7.5, 3.8), dpi=110)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot()
    fig.patch.set_facecolor(_BG)
    ax.set_facecolor(_PANEL)

    for i, (label, pts) in enumerate(series):
        xs = [datetime.fromtimestamp(ts, tz=timezone.utc) for ts, _ in pts]
        ys = [v for _, v in pts]
        ax.plot(
            xs,
            ys,
            color=_COLORS[i % len(_COLORS)],
            linewidth=1.8,
            marker="o",
            markersize=2.5,
            label=label,
        )

    # Event markers (e.g. sent commands): dashed vertical lines + rotated labels.
    for ts, label in (events or []):
        x = datetime.fromtimestamp(ts, tz=timezone.utc)
        ax.axvline(x, color=_EVENT, linestyle="--", linewidth=1.0, alpha=0.75)
        ax.annotate(
            label,
            xy=(x, 1.0),
            xycoords=("data", "axes fraction"),
            xytext=(-3, -4),
            textcoords="offset points",
            rotation=90,
            va="top",
            ha="right",
            fontsize=7,
            color=_EVENT,
        )

    ax.set_title(title, color=_TEXT, fontsize=11, fontweight="bold")
    ax.set_xlabel(x_label, color=_MUTED, fontsize=9)
    if y_label:
        ax.set_ylabel(y_label, color=_MUTED, fontsize=9)
    ax.tick_params(colors=_MUTED, labelsize=8)
    for spine in ax.spines.values():
        spine.set_color(_GRID)
    ax.grid(True, color=_GRID, alpha=0.4, linewidth=0.6)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S"))
    if len(series) > 1:
        ax.legend(facecolor=_PANEL, edgecolor=_GRID, labelcolor=_TEXT, fontsize=8)
    fig.autofmt_xdate(rotation=0, ha="center")
    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_BG)
    return buf.getvalue()
