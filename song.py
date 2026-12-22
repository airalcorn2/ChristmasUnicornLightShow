"""Drives the Christmas Unicorn's mouth and lights to a pre-recorded song,
instead of live audio (equalizer.py) or ElevenLabs-aligned speech (talk.py).

Two stages, run separately because the first is slow and only needs to
happen once per song:

    (1) `prep`: Demucs isolates the song's vocal stem. Rhubarb Lip Sync
        classifies that stem's mouth shape moment-by-moment, purely from
        the audio - no lyrics/transcript needed, and (confirmed by
        directly comparing its output against the full, un-isolated mix
        on a real 1947 recording) isolating the vocals first matters a
        lot: the full mix shows the mouth "open" 40-100%+ of the time
        even during a purely instrumental intro with no singing at all,
        while the isolated vocal stays silent there as it should.
        Rhubarb's own shape vocabulary (A-H, X) collapses to this
        project's two physical shapes the same way voice.py's
        per-character classification does: closed only for {A, X} (lips
        together for P/B/M, or idle/silence) - everything else (any
        other consonant or vowel) is open.

        Body lighting is deliberately *not* audio-reactive here - it's
        hand-cued, the same way a real xLights sequence (or talk.py's own
        Gemini-driven effect tags) is: `prep` also reads `<song>.cues.txt`
        if present (see _load_effect_cues()) for a hand-authored list of
        (start, end, effect, target[, color]) light cues, timed by ear
        against the song. No cue file means no flourishes at all - just
        the plain "lit in its own colors" look the whole song.

        Writes a cache file (<song>.show.json) next to the song.
    (2) `play`: reads that cache, plays the song's own original audio
        aloud, and streams DDP frames via talk.build_talk_frame() - the
        exact same renderer normal conversation uses for its own
        Gemini-driven effect tags - timed against elapsed playback
        instead of ElevenLabs alignment.

Run directly:

    python song.py prep songs/jingle_bells.mp3   # one-time, slow
    python song.py play songs/jingle_bells.mp3 --dry-run
    python song.py play songs/jingle_bells.mp3           # the real thing
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import config
from blink import BlinkState
from ddp import DDPSender
from layout import load_layout
from talk import build_talk_frame

_CLOSED_MOUTH_SHAPES = frozenset("AX")
"""Rhubarb mouth shapes that keep this project's physical mouth closed: A
(lips together for P/B/M) and X (idle/silence, closed+relaxed) - everything
else (B-H) involves a visibly open mouth, for either a vowel or a non-MBP
consonant. This is the acoustic-classifier equivalent of voice.py's own
"only M/B/P closes the mouth" rule for ElevenLabs-aligned speech."""


class SongShow:
    """A song's precomputed mouth-open timeline and hand-authored light
    cues, cached by `prep()` and consumed by `play()`.
    """

    def __init__(
        self,
        duration: float,
        open_intervals: list[tuple[float, float]],
        effect_cues: list[tuple[str, str, str | None, float, float]],
    ) -> None:
        self.duration = duration
        self.open_intervals = open_intervals
        self.effect_cues = effect_cues

    def mouth_open_at(self, elapsed: float) -> bool:
        """Return whether the mouth should be open ``elapsed`` seconds into
        playback - same convention as voice.SpeechResult.mouth_open_at().
        """
        return any(start <= elapsed < end for start, end in self.open_intervals)

    def effect_at(self, elapsed: float) -> tuple[str, str, str | None] | None:
        """Return the (name, target, color) of the light effect active
        ``elapsed`` seconds into playback, or None - same convention as
        voice.SpeechResult.effect_at().
        """
        for name, target, color, start, end in self.effect_cues:
            if start <= elapsed < end:
                return (name, target, color)
        return None

    def to_json(self) -> dict:
        return {
            "duration": self.duration,
            "open_intervals": self.open_intervals,
            "effect_cues": self.effect_cues,
        }

    @classmethod
    def from_json(cls, data: dict) -> SongShow:
        return cls(
            duration=data["duration"],
            open_intervals=[tuple(interval) for interval in data["open_intervals"]],
            effect_cues=[tuple(cue) for cue in data["effect_cues"]],
        )


def _run_demucs(song_path: Path, work_dir: Path) -> Path:
    """Split ``song_path`` into isolated vocal/instrumental stems under
    ``work_dir`` via Demucs (config.DEMUCS_MODEL, two-stem mode) and
    return the vocal stem's path - the instrumental stem goes unused
    (body lighting is hand-cued, not audio-reactive - see this module's
    own docstring). Pure local inference - no network calls, no API key,
    deterministic output - but the slow step (close to real-time on CPU;
    confirmed ~85s for a 2:48 song).
    """
    subprocess.run(
        [
            sys.executable,
            "-m",
            "demucs",
            "--two-stems=vocals",
            "-n",
            config.DEMUCS_MODEL,
            "-o",
            str(work_dir),
            str(song_path),
        ],
        check=True,
    )
    return work_dir / config.DEMUCS_MODEL / song_path.stem / "vocals.wav"


def _decode_to_wav(src_path: Path, dst_path: Path, sample_rate: int) -> None:
    """Decode/resample ``src_path`` to a mono WAV file at ``sample_rate`` -
    Rhubarb requires an actual WAVE file (not just raw PCM), regardless of
    whatever format/rate the source happens to already be in.
    """
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(src_path),
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            str(dst_path),
        ],
        check=True,
    )


def _probe_duration(path: Path) -> float:
    """Return ``path``'s duration in seconds via ffprobe."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


def _run_rhubarb(vocals_wav: Path, output_json: Path) -> list[tuple[float, float]]:
    """Classify ``vocals_wav``'s mouth shape moment-by-moment via Rhubarb's
    acoustic-only "phonetic" recognizer (no lyrics/transcript needed - see
    this module's own docstring) and collapse the result to this
    project's (start, end) open-interval convention.
    """
    subprocess.run(
        [config.RHUBARB_PATH, "-r", "phonetic", "-f", "json", "-o", str(output_json), str(vocals_wav)],
        check=True,
        capture_output=True,
    )
    cues = json.loads(output_json.read_text())["mouthCues"]

    intervals: list[tuple[float, float]] = []
    open_start: float | None = None
    open_end: float | None = None
    for cue in cues:
        is_open = cue["value"] not in _CLOSED_MOUTH_SHAPES
        if is_open:
            if open_start is None:
                open_start = cue["start"]
            open_end = cue["end"]
        elif open_start is not None:
            assert open_end is not None  # Always set alongside open_start, above.
            intervals.append((open_start, open_end))
            open_start = open_end = None
    if open_start is not None:
        assert open_end is not None  # Always set alongside open_start, above.
        intervals.append((open_start, open_end))
    return intervals


def _load_effect_cues(song_path: Path) -> list[tuple[str, str, str | None, float, float]]:
    """Parse ``<song>.cues.txt`` (if present) into (name, target, color,
    start, end) effect cues - config.EFFECT_NAMES/EFFECT_TARGETS/
    EFFECT_COLOR_PALETTE, the same five-tuple convention
    voice.SpeechResult.effect_cues already uses for Gemini's own live
    bracket tags. Hand-authored by ear against the song's own timeline
    (seconds in, not character offsets in some text - there's no lyrics
    transcript to anchor character offsets to here), one cue per line:

        <start> <end> <effect> <target> [color]

    e.g. ``42.0 48.0 sparkle Horn``. Blank lines and lines starting with
    ``#`` are ignored. No file at all means no flourishes - just
    talk.build_talk_frame()'s plain "lit in its own colors" look for the
    whole song.
    """
    cues_path = song_path.with_suffix(".cues.txt")
    if not cues_path.exists():
        return []

    cues: list[tuple[str, str, str | None, float, float]] = []
    for lineno, raw_line in enumerate(cues_path.read_text().splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) not in (4, 5):
            raise SystemExit(f"{cues_path}:{lineno}: expected 'start end effect target [color]', got {raw_line!r}")
        start, end, name, target = parts[:4]
        color = parts[4] if len(parts) == 5 else None
        if name not in config.EFFECT_NAMES:
            raise SystemExit(f"{cues_path}:{lineno}: unknown effect {name!r} (expected one of {config.EFFECT_NAMES})")
        if target not in config.EFFECT_TARGETS:
            raise SystemExit(
                f"{cues_path}:{lineno}: unknown target {target!r} (expected one of {config.EFFECT_TARGETS})"
            )
        if (color is not None) and (color not in config.EFFECT_COLOR_PALETTE):
            raise SystemExit(
                f"{cues_path}:{lineno}: unknown color {color!r} "
                f"(expected one of {tuple(config.EFFECT_COLOR_PALETTE)})"
            )
        cues.append((name, target, color, float(start), float(end)))
    return cues


def prep(song_path: Path, output_path: Path | None = None) -> None:
    """Run the full offline pipeline (Demucs -> Rhubarb, plus reading any
    hand-authored cue file) for ``song_path`` and write the resulting
    SongShow cache to ``output_path`` (default: ``song_path`` with its
    extension replaced by ``.show.json``).
    """
    output_path = output_path or song_path.with_suffix(".show.json")
    effect_cues = _load_effect_cues(song_path)

    with tempfile.TemporaryDirectory() as work_dir_str:
        work_dir = Path(work_dir_str)

        # Demucs/Rhubarb write their own progress output directly to the
        # terminal, which otherwise interleaves oddly with these prints -
        # Python's own stdout is line-buffered by default when attached to
        # a terminal, but not guaranteed to flush before a subprocess's
        # own direct writes land.
        print(f"Isolating vocals ({config.DEMUCS_MODEL})...", flush=True)
        vocals_wav = _run_demucs(song_path, work_dir)

        print("Classifying mouth shapes (Rhubarb, acoustic-only)...", flush=True)
        vocals_for_rhubarb = work_dir / "vocals_for_rhubarb.wav"
        _decode_to_wav(vocals_wav, vocals_for_rhubarb, sample_rate=16000)
        open_intervals = _run_rhubarb(vocals_for_rhubarb, work_dir / "rhubarb_output.json")

    duration = _probe_duration(song_path)
    show = SongShow(duration, open_intervals, effect_cues)
    output_path.write_text(json.dumps(show.to_json()))
    print(f"Wrote {output_path} ({duration:.1f}s, {len(open_intervals)} open intervals, {len(effect_cues)} light cues)")


def _decode_song_for_playback(song_path: Path) -> Path:
    """Decode ``song_path`` to a temporary WAV file for paplay/aplay (which
    don't decode mp3 themselves) - before the timing-critical clock
    starts, same reasoning as talk.py's play_speech().
    """
    wav_file = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    wav_file.close()
    wav_path = Path(wav_file.name)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(song_path), str(wav_path)], check=True
    )
    return wav_path


def play(
    song_path: Path,
    controller_ip: str | None,
    brightness: float,
    use_official_colors: bool,
    dry_run: bool,
    pi: bool = False,
) -> None:
    """Play ``song_path``'s own audio aloud while streaming DDP frames built
    from its prep() cache, timed against elapsed playback.
    """
    cache_path = song_path.with_suffix(".show.json")
    if not cache_path.exists():
        raise SystemExit(f"No prep cache at {cache_path} - run `song.py prep {song_path}` first.")
    show = SongShow.from_json(json.loads(cache_path.read_text()))

    layout = load_layout()
    ip = controller_ip or layout.controller_ip
    band_config = config.official_band_config() if use_official_colors else config.BAND_CONFIG
    print(f"Song: {song_path} ({show.duration:.1f}s, {len(show.effect_cues)} light cues)")
    print(f"Target: {ip} (DDP)" if not dry_run else "Dry run: not sending DDP packets")

    blink = BlinkState()
    sender = None if dry_run else DDPSender(ip)
    wav_path = _decode_song_for_playback(song_path)
    try:
        if pi:
            player = subprocess.Popen(
                ["aplay", "-D", config.PI_SPEAKER_DEVICE, str(wav_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            player = subprocess.Popen(["paplay", "--latency-msec=20", str(wav_path)])

        start = time.monotonic()
        frame_interval = 1.0 / config.FPS
        next_send = start
        end_at = start + show.duration
        try:
            while time.monotonic() < end_at:
                now = time.monotonic()
                if now >= next_send:
                    next_send = now + frame_interval
                    elapsed = now - start
                    mouth_open = show.mouth_open_at(elapsed)
                    eye_open = blink.is_open(now)
                    effect = show.effect_at(elapsed)
                    if dry_run:
                        mouth = "open" if mouth_open else "closed"
                        eye = "open" if eye_open else "closed"
                        print(f"t={elapsed:6.1f}s mouth:{mouth} eye:{eye} effect:{effect}", end="\r")
                    else:
                        assert sender is not None
                        sender.send_frame(
                            build_talk_frame(layout, mouth_open, eye_open, brightness, band_config, effect, now)
                        )
        except KeyboardInterrupt:
            pass
        finally:
            player.terminate()
            player.wait(timeout=5)
    finally:
        wav_path.unlink(missing_ok=True)
        if sender is not None:
            sender.close()


def main() -> None:
    """Parse CLI arguments and run the requested stage (prep or play)."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    prep_parser = subparsers.add_parser("prep", help="One-time, slow: analyze a song and cache the result.")
    prep_parser.add_argument("song", type=Path, help="Path to the song's audio file (any ffmpeg-readable format).")
    prep_parser.add_argument(
        "--output", type=Path, default=None, help="Cache path (default: <song> with a .show.json extension)."
    )

    play_parser = subparsers.add_parser("play", help="Play a previously-prepped song against the real hardware.")
    play_parser.add_argument("song", type=Path, help="Path to the song's audio file (must already be prepped).")
    play_parser.add_argument("--controller-ip", default=None, help="Override the IP parsed from xlights_networks.xml.")
    play_parser.add_argument(
        "--brightness",
        type=float,
        default=0.3,
        help="0-1 overall power cap on every group's peak color (defaults to a dim 0.3).",
    )
    play_parser.add_argument(
        "--official-colors",
        action="store_true",
        help="Use each group's dominant color from the real show instead of config.BAND_CONFIG's hand-picked ones.",
    )
    play_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print mouth/eye/effect state instead of sending DDP packets (song still plays aloud).",
    )
    play_parser.add_argument(
        "--pi",
        action="store_true",
        help="Play through the Raspberry Pi's own speaker (config.PI_SPEAKER_DEVICE) via ALSA, instead of PulseAudio.",
    )
    args = parser.parse_args()

    if args.command == "prep":
        prep(args.song, args.output)
    else:
        play(
            args.song,
            controller_ip=args.controller_ip,
            brightness=max(0.0, min(1.0, args.brightness)),
            use_official_colors=args.official_colors,
            dry_run=args.dry_run,
            pi=args.pi,
        )


if __name__ == "__main__":
    sys.exit(main())
