"""Drives the Christmas Unicorn's lights as a live-audio equalizer.

Captures audio, extracts a smoothed energy level per frequency band, colors
each named light group (Hat, Horn, Mane, ...) by its band's energy, and
streams the resulting pixel frame to the Genius Pixel 16 controller over DDP.

Run directly:

    .venv/bin/python equalizer.py --list-devices   # Find a source name.
    .venv/bin/python equalizer.py --dry-run        # Print levels, no network traffic.
    .venv/bin/python equalizer.py                  # Send DDP to the real controller.
"""

from __future__ import annotations

import argparse
import colorsys
import queue
import sys
import time

import numpy as np

import audio
import config
from blink import BlinkState
from ddp import DDPSender
from layout import UnicornLayout, load_layout


def build_frame(
    layout: UnicornLayout,
    levels: dict[str, float],
    eye_open: bool,
    mouth_open: bool,
    band_config: dict[str, config.BandConfig] | None = None,
    brightness: float = 1.0,
) -> bytes:
    """Render one DDP payload: each configured band's pixels set to its peak
    color scaled by its current level (0-1) and by ``brightness`` (0-1, an
    overall safety/power cap applied on top of the level).

    ``band_config`` defaults to ``config.BAND_CONFIG`` (the hand-picked
    colors) but can be ``config.official_band_config()`` instead, to use the
    real show's own colors - see run()'s ``use_official_colors``. Either
    way, see ``config.BAND_CONFIG``'s docstring for how "Eye" (``eye_open``
    picks which of "Open Eye"/"Closed Eye" is actually lit) and the mouth
    (not a band at all; it mirrors Head's own color/level, with
    ``mouth_open`` picking "Open Mouth" or "Closed Mouth") are handled.
    ``mouth_open`` should come from the fast-release
    ``BandAnalyzer.gate_levels``, not ``levels`` itself - see run()'s call
    site.
    """
    band_config = band_config if band_config is not None else config.BAND_CONFIG
    frame = np.zeros((layout.total_pixels, 3), dtype=np.uint8)

    def paint(group_name: str, peak_color: tuple[int, int, int], level: float) -> None:
        nodes = layout.groups[group_name]
        color = np.array(peak_color, dtype=np.float64) * level * brightness
        pixel_indices = [layout.node_to_pixel_index(n) for n in nodes]
        frame[pixel_indices] = color.astype(np.uint8)

    for name, (_, _, peak_color) in band_config.items():
        group_name = ("Open Eye" if eye_open else "Closed Eye") if name == "Eye" else name
        paint(group_name, peak_color, levels[name])

    _, _, head_color = band_config["Head"]
    mouth_group = "Open Mouth" if mouth_open else "Closed Mouth"
    paint(mouth_group, head_color, levels["Head"])

    return frame.tobytes()


def log_spaced_bands(count: int) -> dict[str, tuple[float, float]]:
    """Divide [config.PER_PIXEL_LOW_HZ, config.PER_PIXEL_HIGH_HZ) into
    ``count`` logarithmically-spaced bands, keyed by their pixel index as
    a string ("0", "1", ...) - log spacing matches how musical/audible
    energy is actually distributed (an octave is a doubling in frequency
    regardless of where it starts), unlike a linear split, which would
    leave most high-index pixels all starving for energy in a narrow
    sliver of mostly-silent high treble.
    """
    edges = np.geomspace(config.PER_PIXEL_LOW_HZ, config.PER_PIXEL_HIGH_HZ, count + 1)
    return {str(i): (float(edges[i]), float(edges[i + 1])) for i in range(count)}


def pixel_hue_colors(count: int) -> list[tuple[int, int, int]]:
    """Each pixel's own fixed, full-brightness color (0-255 per channel), by
    its position in the low-to-high frequency sweep - a hue-wheel sweep (see
    config.PER_PIXEL_HUE_SPAN for why this doesn't cover the full wheel),
    converted to RGB once up front so build_frame_per_pixel() can scale it
    by level the same way for every color scheme (see pixel_gradient_colors()
    for the other one). Computed once at startup, since a pixel's base color
    never changes - only its brightness (driven by that pixel's own band's
    current level) does.
    """
    if count == 1:
        hues = [0.0]
    else:
        hues = [(i / (count - 1)) * config.PER_PIXEL_HUE_SPAN for i in range(count)]
    rgb = [colorsys.hsv_to_rgb(hue, 1.0, 1.0) for hue in hues]
    return [(int(r * 255), int(g * 255), int(b * 255)) for r, g, b in rgb]


def pixel_gradient_colors(
    count: int, low_color: tuple[int, int, int], high_color: tuple[int, int, int]
) -> list[tuple[int, int, int]]:
    """Each pixel's own fixed, full-brightness color (0-255 per channel), by
    interpolating each RGB channel from ``low_color`` (the lowest-frequency
    pixel) through white at the midpoint to ``high_color`` (the highest), by
    position in the sweep - an alternative to pixel_hue_colors()'s hue-wheel
    sweep, for when the user wants to pick the two endpoint colors directly
    rather than get whatever a hue sweep produces. The white midpoint keeps
    the two halves visually distinct rather than a flat low-to-high blend,
    which would otherwise pass through a muddy, desaturated mix of the two
    colors right in the middle of the body.

    Each half's blend is shaped by config.PER_PIXEL_GRADIENT_SHARPNESS (see
    its own comments) rather than interpolated linearly in ``t`` - a plain
    linear blend spends a large fraction of each half pale/washed-out well
    before reaching white, which reads as "too many pixels are whitish"
    rather than a crisp two-color gradient with a brief white seam.
    """
    if count == 1:
        return [low_color]
    low = np.array(low_color, dtype=np.float64)
    white = np.array((255, 255, 255), dtype=np.float64)
    high = np.array(high_color, dtype=np.float64)
    power = config.PER_PIXEL_GRADIENT_SHARPNESS
    blended = []
    for i in range(count):
        t = i / (count - 1)
        if t <= 0.5:
            blended.append(low + (white - low) * (t / 0.5) ** power)
        else:
            blended.append(white + (high - white) * ((t - 0.5) / 0.5) ** (1.0 / power))
    return [(int(r), int(g), int(b)) for r, g, b in blended]


def build_frame_per_pixel(
    layout: UnicornLayout,
    levels: dict[str, float],
    base_colors: list[tuple[int, int, int]],
    eye_open: bool,
    mouth_open: bool,
    brightness: float = 1.0,
) -> bytes:
    """Render one DDP payload for --per-pixel mode: every pixel colored by
    its OWN fixed base color (see pixel_hue_colors()/pixel_gradient_colors())
    scaled by its OWN frequency band's current level (0-1, see
    log_spaced_bands()) and by ``brightness`` - the classic spectrum-analyzer
    look, applied across the whole body at once rather than build_frame()'s
    one-color-per-named-group scheme.

    eye_open/mouth_open still pick which of the two physical shapes
    (Open/Closed) is actually showing, same as build_frame() - but
    unlike build_frame(), neither gets a special fixed color here; the
    *inactive* shape's pixels are simply left dark (blanked below) so
    they don't show through, and the *active* shape's pixels are just
    more pixels in the sweep, not special-cased.

    A handful of nodes are deliberately members of BOTH Open Eye and
    Closed Eye (per layout.FACE_INFO_GROUPS' own docstring: "a blink
    lights a subset of the open eye's own pixels, not a disjoint set") -
    blanking "every node in the inactive group" without first excluding
    whichever of those are ALSO in the active group would blank them
    unconditionally, every frame, regardless of eye_open - confirmed
    live: those are the exact pixels that never lit up either open or
    closed. Same reasoning applies to the mouth, even though Open/Closed
    Mouth don't currently share any nodes in practice.
    """
    frame = np.zeros((layout.total_pixels, 3), dtype=np.uint8)

    eye_group = "Open Eye" if eye_open else "Closed Eye"
    inactive_eye = "Closed Eye" if eye_open else "Open Eye"
    mouth_group = "Open Mouth" if mouth_open else "Closed Mouth"
    inactive_mouth = "Closed Mouth" if mouth_open else "Open Mouth"
    active_eye_nodes = set(layout.groups[eye_group])
    active_mouth_nodes = set(layout.groups[mouth_group])
    skip = {
        layout.node_to_pixel_index(n)
        for n in layout.groups[inactive_eye]
        if n not in active_eye_nodes
    }
    skip |= {
        layout.node_to_pixel_index(n)
        for n in layout.groups[inactive_mouth]
        if n not in active_mouth_nodes
    }

    for i in range(layout.total_pixels):
        if i in skip:
            continue
        value = min(levels[str(i)], 1.0) * brightness
        color = np.array(base_colors[i], dtype=np.float64) * value
        frame[i] = color.astype(np.uint8)

    return frame.tobytes()


def _vocal_gate_pixels(bands: dict[str, tuple[float, float]]) -> list[str]:
    """Which --per-pixel band names (pixel indices, as strings) fall
    within config.MOUTH_GATE_BANDS' own vocal-formant frequency range -
    the per-pixel equivalent of run()'s named-band vocal_gate average,
    using whichever band's midpoint lands inside that same range rather
    than named bands that don't exist in --per-pixel mode. Computed once
    at startup, same reasoning as pixel_hue_colors().
    """
    low = min(config.BAND_CONFIG[name][0] for name in config.MOUTH_GATE_BANDS)
    high = max(config.BAND_CONFIG[name][1] for name in config.MOUTH_GATE_BANDS)
    return [name for name, (band_low, band_high) in bands.items() if low <= (band_low + band_high) / 2 < high]


def run(
    device: str | None,
    controller_ip: str | None,
    fps: int,
    brightness: float,
    use_official_colors: bool,
    dry_run: bool,
    pi: bool = False,
    per_pixel: bool = False,
    low_color: tuple[int, int, int] | None = None,
    high_color: tuple[int, int, int] | None = None,
    static: bool = False,
) -> None:
    """Capture audio and drive the lights (or print levels) until interrupted.

    ``device`` is a PulseAudio/PipeWire source name, or ``None`` for the
    default loopback source - unless ``pi`` is set (see below), in which
    case ``device`` is ignored and config.PI_MIC_DEVICE is used instead.
    ``controller_ip`` overrides the IP parsed from xlights_networks.xml.
    ``brightness`` (0-1) is an overall power cap applied on top of each
    band's own level. ``use_official_colors`` swaps in
    ``config.official_band_config()`` (the real show's own colors) instead of
    ``config.BAND_CONFIG``'s hand-picked ones. In ``dry_run``, no DDP packets
    are sent - band levels are printed instead.

    ``pi``: capture from the Raspberry Pi's own USB mic via ALSA directly
    (config.PI_MIC_DEVICE), instead of PulseAudio/PipeWire's loopback
    monitor - the Pi has no PulseAudio-compat socket (same reasoning as
    talk.py's --pi mode). Unlike talk.py, there's no gamepad/speaker
    involved here - this just swaps which microphone the equalizer reacts
    to, from "whatever this machine is playing" to "whatever's happening
    in the room, picked up by the Pi's own mic".

    ``per_pixel``: an alternate equalizer mode - every individual pixel
    gets its own frequency band (see log_spaced_bands()) and a fixed base
    color by position, instead of build_frame()'s one-color-per-named-
    body-part scheme. ``use_official_colors``/``band_config`` don't apply
    in this mode (there's no notion of a "group's own color" left to
    override) - everything else (brightness, mouth gate, eye blink) still
    works the same way. ``low_color``/``high_color``, if both given, pick
    the two endpoint RGB colors for a linear gradient across the sweep,
    through white at the midpoint (see pixel_gradient_colors()), instead
    of the default hue-wheel sweep (pixel_hue_colors()).

    ``static``: skip audio capture entirely and just hold every band/pixel
    at full brightness forever (the eye still blinks) - for lighting the
    prop up as a plain decoration (e.g., with ``use_official_colors``) with
    no microphone/audio source needed at all, rather than an audio-reactive
    display that goes dark without music playing.
    """
    layout = load_layout()
    ip = controller_ip or layout.controller_ip
    band_config = config.official_band_config() if use_official_colors else config.BAND_CONFIG
    print(f"Groups: {', '.join(layout.groups)}")
    print(f"Total pixels: {layout.total_pixels}")
    if per_pixel:
        if (low_color is not None) and (high_color is not None):
            print(f"Colors: --per-pixel linear gradient {low_color} -> white -> {high_color}")
        else:
            print("Colors: --per-pixel spectrum sweep (one band + fixed hue per pixel)")
    else:
        print(f"Colors: {'official show colors' if use_official_colors else 'hand-picked (config.BAND_CONFIG)'}")
    print(f"Target: {ip} (DDP)" if not dry_run else "Dry run: not sending DDP packets")

    base_colors: list[tuple[int, int, int]] = []
    vocal_gate_pixels: list[str] = []
    if per_pixel:
        bands = log_spaced_bands(layout.total_pixels)
        if (low_color is not None) and (high_color is not None):
            base_colors = pixel_gradient_colors(layout.total_pixels, low_color, high_color)
        else:
            base_colors = pixel_hue_colors(layout.total_pixels)
        vocal_gate_pixels = _vocal_gate_pixels(bands)
        analyzer = audio.BandAnalyzer(bands=bands)
    else:
        analyzer = audio.BandAnalyzer()
    blink = BlinkState()
    mouth_open = False
    sender = None if dry_run else DDPSender(ip)
    frame_interval = 1.0 / fps

    if sender is not None:
        # Light the whole unicorn immediately, rather than leaving it dark
        # until the first real audio block arrives - AudioStream's own
        # startup (waking an idle sink) can take a second or two (see
        # audio.py/README's Notes), and real band levels take a moment to
        # ramp up past NOISE_FLOOR even once audio is flowing.
        if per_pixel:
            initial_levels = {str(i): 1.0 for i in range(layout.total_pixels)}
            sender.send_frame(build_frame_per_pixel(layout, initial_levels, base_colors, True, False, brightness))
        else:
            initial_levels = {name: 1.0 for name in band_config}
            sender.send_frame(
                build_frame(layout, initial_levels, True, False, band_config, brightness)
            )

    if static:
        # No audio capture at all - just hold every band/pixel at its own
        # full-brightness color (the above initial frame) forever, with the
        # eye still blinking naturally, rather than modulating by live
        # audio levels. Lets the prop sit lit as a plain decoration (no mic
        # needed) instead of only lighting up while music happens to be
        # playing - see run()'s own ``static`` docstring.
        print("Static mode: holding every band/pixel at full brightness, no audio capture.")
        levels = (
            {str(i): 1.0 for i in range(layout.total_pixels)}
            if per_pixel
            else {name: 1.0 for name in band_config}
        )
        try:
            while True:
                now = time.monotonic()
                eye_open = blink.is_open(now)
                if per_pixel:
                    frame_bytes = build_frame_per_pixel(layout, levels, base_colors, eye_open, False, brightness)
                else:
                    frame_bytes = build_frame(layout, levels, eye_open, False, band_config, brightness)
                if dry_run:
                    print(f"eye:{'open' if eye_open else 'closed'}", end="\r")
                else:
                    assert sender is not None
                    sender.send_frame(frame_bytes)
                time.sleep(frame_interval)
        except KeyboardInterrupt:
            pass
        finally:
            if sender is not None:
                sender.close()
        return

    capture_device = config.PI_MIC_DEVICE if pi else device
    backend = "alsa" if pi else "pulse"
    try:
        with audio.AudioStream(device=capture_device, backend=backend) as stream:
            next_send = time.monotonic()
            while True:
                try:
                    block = stream.read_block(timeout=1.0)
                except queue.Empty:
                    # No audio right now (e.g., the system sink just woke up from
                    # idle, or the source briefly glitched) - keep looping instead
                    # of crashing; BandAnalyzer's RELEASE will decay levels to 0.
                    continue
                levels = analyzer.process(block)
                # The mouth-open decision uses the fast-release gate level,
                # not `levels` itself (slow-release, tuned for smooth visual
                # brightness) - otherwise, during continuous vocal energy,
                # the mouth gets stuck "open" because the slow envelope
                # rarely decays back below the threshold between phrases.
                # Hysteresis (two thresholds, not one) avoids flutter when
                # the gate level hovers right at the line - see config.py's
                # comments. Gated off the vocal formant range rather than
                # bass, so the mouth tracks singing, not the beat - either
                # config.MOUTH_GATE_BANDS directly, or (--per-pixel) every
                # pixel-band whose midpoint falls in that same range.
                gate_levels = analyzer.gate_levels
                gate_band_names = vocal_gate_pixels if per_pixel else config.MOUTH_GATE_BANDS
                vocal_gate = sum(gate_levels[name] for name in gate_band_names) / len(gate_band_names)
                if mouth_open:
                    mouth_open = vocal_gate > config.MOUTH_CLOSE_THRESHOLD
                else:
                    mouth_open = vocal_gate > config.MOUTH_OPEN_THRESHOLD

                now = time.monotonic()
                if now >= next_send:
                    next_send = now + frame_interval
                    eye_open = blink.is_open(now)
                    if dry_run:
                        eye = "open" if eye_open else "closed"
                        mouth = "open" if mouth_open else "closed"
                        if per_pixel:
                            mean_level = sum(levels.values()) / len(levels)
                            print(f"mean_level:{mean_level:.2f} vocal_gate:{vocal_gate:.2f} eye:{eye} mouth:{mouth}", end="\r")
                        else:
                            bars = " ".join(f"{name}:{levels[name]:.2f}" for name in levels)
                            print(f"{bars} vocal_gate:{vocal_gate:.2f} eye:{eye} mouth:{mouth}", end="\r")
                    else:
                        assert sender is not None
                        if per_pixel:
                            pixel_bytes = build_frame_per_pixel(layout, levels, base_colors, eye_open, mouth_open, brightness)
                        else:
                            pixel_bytes = build_frame(
                                layout, levels, eye_open, mouth_open, band_config, brightness
                            )
                        sender.send_frame(pixel_bytes)
    except KeyboardInterrupt:
        pass
    finally:
        if sender is not None:
            sender.close()


def _parse_color(text: str) -> tuple[int, int, int]:
    """Parse a CLI color argument, e.g., ``"ff0000"`` or ``"255,0,0"`` - same
    accepted forms as test_lights.py's own ``parse_color()``.
    """
    text = text.strip().lstrip("#")
    if "," in text:
        parts = [int(p) for p in text.split(",")]
    else:
        parts = [int(text[i : i + 2], 16) for i in (0, 2, 4)]
    if (len(parts) != 3) or (any(not 0 <= p <= 255 for p in parts)):
        raise argparse.ArgumentTypeError(f"invalid color: {text!r} (use e.g., 'ff0000' or '255,0,0')")
    return (parts[0], parts[1], parts[2])


def main() -> None:
    """Parse CLI arguments and run the equalizer (or list audio devices)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--list-devices", action="store_true", help="List audio devices and exit."
    )
    parser.add_argument(
        "--device",
        default=None,
        help="PulseAudio/PipeWire source name to record from (use --list-devices to "
        "find it). Defaults to the default sink's monitor, i.e., this machine's "
        "audio output. Ignored with --pi, which always uses config.PI_MIC_DEVICE.",
    )
    parser.add_argument(
        "--pi",
        action="store_true",
        help="Capture from the Raspberry Pi's own USB mic (config.PI_MIC_DEVICE) via "
        "ALSA directly, instead of PulseAudio/PipeWire's loopback monitor - the Pi has "
        "no PulseAudio-compat socket. Reacts to whatever's happening in the room, "
        "picked up by the mic, rather than this machine's own audio output. --device "
        "is ignored in this mode.",
    )
    parser.add_argument(
        "--controller-ip",
        default=None,
        help="Override the controller IP parsed from xlights_networks.xml.",
    )
    parser.add_argument("--fps", type=int, default=config.FPS, help="Pixel update rate.")
    parser.add_argument(
        "--brightness",
        type=float,
        default=0.3,
        help="0-1 overall power cap on top of each band's own level (defaults to a dim "
        "0.3, matching test_lights.py's safety default, so a first run doesn't blast "
        "the string at full power).",
    )
    parser.add_argument(
        "--official-colors",
        action="store_true",
        help="Use each group's dominant color from the real show's rendered .fseq "
        "(see show_colors.py) instead of config.BAND_CONFIG's hand-picked ones.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print band levels instead of sending DDP packets (no hardware needed).",
    )
    parser.add_argument(
        "--static",
        action="store_true",
        help="Just turn the whole unicorn on and hold it at full brightness, no microphone/audio "
        "needed - the eye still blinks, but nothing reacts to music. Combine with "
        "--official-colors for a plain always-on decoration display.",
    )
    parser.add_argument(
        "--per-pixel",
        action="store_true",
        help="Alternate mode: every individual pixel gets its own frequency band and "
        "a fixed hue by position (low-to-high frequency sweep), instead of one color "
        "per named body part - the classic spectrum-analyzer look, across the whole "
        "body at once. --official-colors has no effect in this mode.",
    )
    parser.add_argument(
        "--low-color",
        type=_parse_color,
        default=None,
        help="--per-pixel only: lowest-frequency pixel's color, e.g., 'ff0000' or "
        "'255,0,0'. Requires --high-color too; together they replace the default "
        "hue-wheel sweep with a linear gradient between the two, through white at "
        "the midpoint.",
    )
    parser.add_argument(
        "--high-color",
        type=_parse_color,
        default=None,
        help="--per-pixel only: highest-frequency pixel's color - see --low-color.",
    )
    args = parser.parse_args()

    if args.list_devices:
        audio.list_devices(pi=args.pi)
        return

    if (args.low_color is None) != (args.high_color is None):
        parser.error("--low-color and --high-color must be given together.")

    run(
        device=args.device,
        controller_ip=args.controller_ip,
        pi=args.pi,
        fps=args.fps,
        brightness=max(0.0, min(1.0, args.brightness)),
        use_official_colors=args.official_colors,
        dry_run=args.dry_run,
        per_pixel=args.per_pixel,
        low_color=args.low_color,
        high_color=args.high_color,
        static=args.static,
    )


if __name__ == "__main__":
    sys.exit(main())
