"""Record ``agentview --demo --with-manager`` as an animated 1080p SVG, using only Rich.

The demo timeline is stepped with a fixed clock, so frames are reproducible. Each frame is a
real snapshot (real readers, real Git) rendered by Rich and exported as SVG. The frames are then
stacked in one SVG file and shown one after another with a CSS animation, which GitHub renders
in an ``<img>`` tag. No screen recorder, ffmpeg or browser is involved.

    python scripts/record_demo.py            # writes docs/demo.svg and docs/screenshot.svg
    python scripts/record_demo.py --check    # validate the committed files and a fresh recording
"""

from __future__ import annotations

import argparse
import html
import io
import math
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from rich.console import Console
from rich.terminal_theme import SVG_EXPORT_THEME, TerminalTheme

from agentview.demo import LOOP_SECONDS, SNAPSHOT_TIME, START_HOLD, DemoWorld
from agentview.demo.timeline import TYPING, timeline
from agentview.render import render_snapshot

# agentmanager's Claude Code session and the readout, split 50/50. Rich draws a cell 12.2 px
# wide and a row 24.4 px tall, plus window chrome, so 156 x 42 cells is 1922 x 1075 px: the
# SVG is then pinned to exactly 1920 x 1080.
WIDTH, HEIGHT = 156, 42
SIZE = (1920, 1080)
# Each frame stays up this long under the next one: a browser that is late to show a frame
# then still shows the previous one, never the empty window.
OVERLAP = 1.0
TYPING_STEP = 0.125  # a frame every 1/8 s while a prompt is being typed
# Rich's window background rectangle, copied behind all frames.
BACKING = r'<rect fill="#[0-9a-fA-F]{6}" stroke="rgba\(255,255,255,0\.35\)"[^>]*/>'
MAX_DEMO_BYTES = 3_000_000
MAX_SCREENSHOT_BYTES = 200_000
TITLE = "agentview --demo"
# Everything Rich's export and combine() write; anything else is not expected in the file.
TAGS = {"svg", "title", "style", "defs", "clipPath", "rect", "g", "circle", "text"}
# What must appear on screen, in this order: the delegation, the question answered from the
# readout, the merge and the close.
STORY = (
    "Claude Code",
    "Spin up four agents",
    "agentview spawn",
    "needs you:",
    "select it in the readout and press",
    "Enter to select",
    "User answered Claude's questions:",
    "Looks good.",
    "merge",
    "agentview close",
    "Closing the agents.",
)
FONT_STACK = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "docs"
# Rich's SVG colours on a pitch-black terminal.
THEME = TerminalTheme(
    (0, 0, 0),
    tuple(SVG_EXPORT_THEME.foreground_color),
    [tuple(SVG_EXPORT_THEME.ansi_colors[i]) for i in range(8)],
    [tuple(SVG_EXPORT_THEME.ansi_colors[i]) for i in range(8, 16)],
)


def render_frames(times: list[float], *, with_manager: bool = True) -> list[str]:
    """One standalone SVG per simulated time; ``with_manager`` adds agentmanager's pane."""
    from agentview.demo.manager_pane import render_with_manager

    width = WIDTH
    frames: list[str] = []
    with DemoWorld() as world:
        builder = world.snapshot_builder()

        for index, seconds in enumerate(times):
            world.advance_to(seconds)
            snapshot = builder.build(world.now, demo=True, refresh_all=True)
            console = Console(
                record=True,
                width=width,
                height=HEIGHT,
                file=io.StringIO(),
                force_terminal=True,
                color_system="truecolor",
                legacy_windows=False,
            )
            if with_manager:
                frame = render_with_manager(
                    snapshot,
                    world.manager_conversation(),
                    width=width,
                    height=HEIGHT,
                    attached=world.attached_conversation(),
                    selected=world.selected,
                )
            else:
                frame = render_snapshot(snapshot, width=width, height=HEIGHT)
            console.print(frame)
            used = len(console.export_text(clear=False).splitlines())
            for _ in range(max(HEIGHT - used, 0)):
                console.print("")  # every frame the same size
            svg = console.export_svg(title=TITLE, unique_id=f"f{index:02d}", theme=THEME)
            frames.append(_local_fonts(svg))
    return frames


def _local_fonts(svg: str) -> str:
    """Drop Rich's web-font download; a local monospace stack keeps the SVG self-contained."""
    svg = re.sub(r"<!--.*?-->", "", svg, flags=re.DOTALL)
    svg = re.sub(r"@font-face\s*\{[^}]*\}", "", svg)
    svg = svg.replace("Fira Code", FONT_STACK)
    # Local monospace fonts are narrower than Rich's 12.2 px cell. Stretch the glyphs to the
    # cell rather than spacing them out, so box-drawing lines are solid instead of dashed.
    return svg.replace(" textLength=", ' lengthAdjust="spacingAndGlyphs" textLength=')


def frame_times() -> list[float]:
    """When each frame is drawn: at every event (it holds until the next one), every
    ``TYPING_STEP`` while a prompt is typed, and each second between, for the ages and
    the spinner."""
    times = {0.0} | {float(when) for when, _ in timeline() if when < LOOP_SECONDS}
    last = max(when for when, _ in timeline())
    for second in range(1, int(last)):  # a tick where nothing else is about to happen
        if all(abs(second - other) > 0.25 for other in times):
            times.add(float(second))
    for start, _, seconds in TYPING:
        steps = round(seconds / TYPING_STEP)
        times |= {start + i * TYPING_STEP for i in range(steps + 1)}
    return sorted(times)


def combine(frames: list[str], durations: list[float], still_index: int) -> str:
    """Stack frames into one SVG that shows frame ``i`` for ``durations[i]`` in a loop.

    Each frame stays visible ``OVERLAP`` seconds into the next one (later frames are drawn on
    top, so this only ever shows the previous frame under a late one), except that no frame
    stays past the end of the loop: the opening frame must be the one on screen as it restarts.
    """
    opening = re.search(r"<svg[^>]*>", frames[0])
    if opening is None:
        raise ValueError("frame is not an SVG document")
    backing = re.search(BACKING, frames[0])
    if backing is None:
        raise ValueError("frame has no window background to put behind the animation")
    total = sum(durations)
    starts = [sum(durations[:i]) for i in range(len(durations))]
    shown = [min(d + OVERLAP, total - s) for d, s in zip(durations, starts, strict=True)]
    css = [f".frame{{visibility:hidden;animation:{total:g}s step-end infinite}}"]
    for seconds in sorted(set(shown)):  # one keyframe set per distinct visible span
        name = _keyframes(seconds)
        # Rounded down, so the last frame is never still up when the loop restarts.
        visible = math.floor(1e6 * seconds / total) / 1e4
        css.append(
            f".{name}{{animation-name:{name}}}@keyframes {name}{{0%{{visibility:visible}}"
            f"{visible:.4f}%{{visibility:hidden}}100%{{visibility:hidden}}}}"
        )
    groups = []
    for index, (frame, begin, seconds) in enumerate(zip(frames, starts, shown, strict=True)):
        inner = frame[frame.index(">", frame.index("<svg")) + 1 : frame.rindex("</svg>")]
        css.append(f"#frame-{index:02d}{{animation-delay:-{total - begin:g}s}}")
        groups.append(f'<g id="frame-{index:02d}" class="frame {_keyframes(seconds)}">{inner}</g>')
    # The opening frame stays up under all the others, so the moment the loop restarts (or any
    # moment a browser is late) can only ever show a frame.
    css.append("#frame-00{animation:none;visibility:visible}")
    css.append(
        "@media (prefers-reduced-motion: reduce){.frame{animation:none}"
        f"#frame-{still_index:02d}{{visibility:visible}}}}"
    )
    # The window's own background, behind every frame: a frame change can never show the page.
    return (
        opening.group(0)
        + f"<title>{TITLE}</title><style>{''.join(css)}</style>"
        + backing.group(0)
        + "".join(groups)
        + "</svg>\n"
    )


def _sized(svg: str) -> str:
    """Pin the SVG's displayed size to 1080p; the drawing scales to it without distortion."""
    width, height = SIZE
    sized = f'<svg width="{width}" height="{height}" preserveAspectRatio="xMidYMid meet" '
    return svg.replace("<svg ", sized, 1)


def _keyframes(duration: float) -> str:
    return f"show{round(duration * 1000)}"


def record(output_dir: Path) -> tuple[Path, Path]:
    times = frame_times()
    durations = [b - a for a, b in zip(times, [*times[1:], float(LOOP_SECONDS)], strict=True)]
    durations[0] += START_HOLD  # the opening frame holds before anything happens
    still = times.index(SNAPSHOT_TIME)
    frames = render_frames(times)
    animated = _sized(combine(frames, durations, still))
    if len(animated.encode("utf-8")) > MAX_DEMO_BYTES:
        raise SystemExit(f"demo.svg would be over {MAX_DEMO_BYTES} bytes; nothing was written")
    output_dir.mkdir(parents=True, exist_ok=True)
    demo_path, still_path = output_dir / "demo.svg", output_dir / "screenshot.svg"
    demo_path.write_text(animated, encoding="utf-8", newline="\n")
    still_path.write_text(_sized(frames[still]), encoding="utf-8", newline="\n")
    return demo_path, still_path


def check(demo: Path, still: Path) -> list[str]:
    """Problems with the generated files (empty when they are fine)."""
    problems = _check(demo, still)
    if not re.search(r"</style>" + BACKING, demo.read_text(encoding="utf-8")):
        problems.append(f"{demo.name} has no background behind its frames")
    try:
        frames, last = _frames(demo), 0
    except ET.ParseError:
        return problems  # already reported
    for phrase in STORY:
        first = next((i for i, text in enumerate(frames) if phrase in text), None)
        if first is None:
            problems.append(f"{demo.name} never shows {phrase!r}")
        elif first < last:
            problems.append(f"{demo.name} shows {phrase!r} too early")
        else:
            last = first
    for path in (demo, still):
        if f'width="{SIZE[0]}" height="{SIZE[1]}"' not in path.read_text(encoding="utf-8")[:400]:
            problems.append(f"{path.name} is not sized {SIZE[0]}x{SIZE[1]}")
    return problems


def _check(demo: Path, still: Path | None) -> list[str]:
    problems: list[str] = []
    for path, budget in ((demo, MAX_DEMO_BYTES), (still, MAX_SCREENSHOT_BYTES)):
        if path is None:
            continue
        data = path.read_bytes()
        if len(data) > budget:
            problems.append(f"{path.name} is {len(data)} bytes (budget {budget})")
        try:
            root = ET.fromstring(data)
        except ET.ParseError as error:
            problems.append(f"{path.name} does not parse: {error}")
            continue
        ids = [el.get("id") for el in root.iter() if el.get("id")]
        if len(ids) != len(set(ids)):
            problems.append(f"{path.name} has duplicate ids")
        text = data.decode("utf-8")
        external = [u for u in re.findall(r"https?://[^\s\"')]+", text) if "www.w3.org" not in u]
        tags = {el.tag.rpartition("}")[2] for el in root.iter()}
        links = [v for el in root.iter() for k, v in el.attrib.items() if k.endswith("href")]
        links += re.findall(r"url\(\s*['\"]?([^)'\"]*)", text)
        if external or tags - TAGS or any(not link.startswith("#") for link in links):
            problems.append(f"{path.name} references external or active content")
    frames = len(re.findall(r'class="frame ', demo.read_text(encoding="utf-8")))
    if frames != len(frame_times()):
        problems.append(f"{demo.name} has {frames} frames, not {len(frame_times())}")
    # The story must be on screen: the busiest moment in the still, the lifecycle in the loop.
    shown = [(demo, _visible(demo))]
    if still is not None:
        still_text = _visible(still)
        shown.append((still, still_text))
        for word in ("agentmanager", "needs", "you", "audit", "api", "ui", "tests", "docs"):
            if word not in still_text:
                problems.append(f"{still.name} does not show {word!r}")
    for path, text in shown:
        if re.search(r"agentview-demo-|AppData|/tmp/|/var/folders/|[A-Za-z]:\\Users", text):
            problems.append(f"{path.name} shows a path from the recording machine")
    return problems


def _frames(path: Path) -> list[str]:
    """Each animation frame's text, in order (text elements only)."""
    groups = [
        el
        for el in ET.fromstring(path.read_bytes()).iter()
        if (el.get("id") or "").startswith("frame-")
    ]
    return [
        " ".join(
            "".join(el.itertext()).replace("\u00a0", " ")
            for el in group.iter()
            if el.tag.endswith("}text")
        )
        for group in groups
    ]


def _visible(path: Path) -> str:
    """The SVG's text with entities decoded and non-breaking spaces turned back into spaces."""
    text = html.unescape(path.read_text(encoding="utf-8"))
    return text.replace("\u00a0", " ")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument(
        "--check", action="store_true", help="generate into a temporary directory and validate"
    )
    args = parser.parse_args(argv)
    if args.check:
        # The committed files are what the README shows; a fresh recording proves the
        # recorder still works. (They are not compared byte for byte: Rich versions differ.)
        committed = tuple(args.output_dir / name for name in ("demo.svg", "screenshot.svg"))
        missing = [f"{p.name} is missing from {p.parent}" for p in committed if not p.is_file()]
        problems = missing or [f"committed {problem}" for problem in check(*committed)]
        with tempfile.TemporaryDirectory() as directory:
            problems += [f"recorded {problem}" for problem in check(*record(Path(directory)))]
        for problem in problems:
            print(f"FAIL {problem}")
        print("ok" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0
    for path in record(args.output_dir):
        print(f"wrote {path} ({path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
