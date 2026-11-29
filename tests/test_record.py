"""The README recorder's frame timing: no gaps, no frame over the loop's seam."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
record_demo = pytest.importorskip("record_demo")

FRAME = (
    '<svg class="rich-terminal" viewBox="0 0 10 10" xmlns="http://www.w3.org/2000/svg">'
    '<rect fill="#000000" stroke="rgba(255,255,255,0.35)" stroke-width="1" x="1" y="1" '
    'width="8" height="8" rx="8"/><text>{}</text></svg>'
)


def windows(svg: str) -> tuple[float, list[tuple[float, float]]]:
    """Each frame's visible span (start, end) in seconds, from the generated CSS."""
    total = float(re.search(r"animation:([\d.]+)s step-end", svg).group(1))
    spans = dict(re.findall(r"@keyframes (\w+)\{0%\{visibility:visible\}([\d.]+)%", svg))
    delays = re.findall(r"#frame-\d+\{animation-delay:-([\d.]+)s\}", svg)
    classes = re.findall(r'class="frame (\w+)"', svg)
    result = []
    for delay, name in zip(delays, classes, strict=True):
        start = (total - float(delay)) % total
        result.append((start, start + float(spans[name]) * total / 100))
    return total, result


def test_frames_overlap_but_none_crosses_the_loop_seam() -> None:
    frames = [FRAME.format(i) for i in range(4)]
    durations = [2.0, 0.5, 0.5, 3.0]
    svg = record_demo.combine(frames, durations, still_index=0)
    total, spans = windows(svg)
    assert total == 6.0
    assert spans[0] == (0.0, 3.0)  # 2 s, plus 1 s under the next frame
    assert spans[1][1] - spans[1][0] == pytest.approx(1.5)
    assert spans[-1][1] == pytest.approx(total)  # the last frame ends exactly at the seam
    for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
        assert end > start  # never a moment with no frame
    assert "</style><rect fill=" in svg  # the window background sits behind every frame


def test_rounding_never_pushes_the_last_frame_past_the_seam() -> None:
    durations = [43.5, 5.0]  # 5 / 48.5 has no short decimal form
    total, spans = windows(record_demo.combine([FRAME.format(i) for i in range(2)], durations, 1))
    assert total - 0.001 < spans[-1][1] <= total


def test_the_opening_frame_is_always_underneath() -> None:
    svg = record_demo.combine([FRAME.format(i) for i in range(3)], [1.0] * 3, still_index=1)
    assert "#frame-00{animation:none;visibility:visible}" in svg


def test_the_still_is_what_reduced_motion_shows() -> None:
    svg = record_demo.combine([FRAME.format(i) for i in range(3)], [1.0] * 3, still_index=1)
    assert "reduce){.frame{animation:none}#frame-01{visibility:visible}}" in svg


def test_a_frame_without_a_window_background_is_refused() -> None:
    with pytest.raises(ValueError):
        record_demo.combine(["<svg><text>x</text></svg>"], [1.0], still_index=0)
