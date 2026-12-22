"""Drives the Christmas Unicorn's mouth and lights to a pre-recorded song,
instead of live audio (equalizer.py) or ElevenLabs-aligned speech (talk.py).

Two stages, run separately because the first is slow and only needs to
happen once per song:

    (1) `prep`: Demucs splits the song into isolated vocal/instrumental
        stems. Rhubarb Lip Sync classifies the vocal stem's mouth shape
        moment-by-moment, purely from the audio - no lyrics/transcript
        needed, and (confirmed by directly comparing its output against
        the full, un-isolated mix on a real 1947 recording) isolating the
        vocals first matters a lot: the full mix shows the mouth "open"
        40-100%+ of the time even during a purely instrumental intro with
        no singing at all, while the isolated vocal stays silent there as
        it should. Rhubarb's own shape vocabulary (A-H, X) collapses to
        this project's two physical shapes the same way voice.py's
        per-character classification does: closed only for {A, X} (lips
        together for P/B/M, or idle/silence) - everything else (any other
        consonant or vowel) is open. The instrumental stem gets analyzed
        the same way equalizer.py analyzes live audio (audio.BandAnalyzer,
        config.BAND_CONFIG), for body-light levels - deliberately the
        instrumental stem, not the full mix or the isolated vocals, so
        body lighting reacts to the music without the vocal stem's own
        energy skewing it. Writes a cache file (<song>.show.json) next to
        the song.
    (2) `play`: reads that cache, plays the song's own original audio
        aloud, and streams DDP frames built from the cache's precomputed
        timeline, timed against elapsed playback - the exact same
        equalizer.build_frame() every other mode uses, just fed this
        song's own precomputed levels instead of live audio.

Run directly:

    .venv/bin/python song.py prep songs/jingle_bells.mp3   # one-time, slow
    .venv/bin/python song.py play songs/jingle_bells.mp3 --dry-run
    .venv/bin/python song.py play songs/jingle_bells.mp3           # the real thing
"""

from __future__ import annotations

import argparse
import bisect
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

import audio
import config
import equalizer
from blink import BlinkState
from ddp import DDPSender
from layout import load_layout

_CLOSED_MOUTH_SHAPES = frozenset("AX")
"""Rhubarb mouth shapes that keep this project's physical mouth closed: A
(lips together for P/B/M) and X (idle/silence, closed+relaxed) - everything
else (B-H) involves a visibly open mouth, for either a vowel or a non-MBP
consonant. This is the acoustic-classifier equivalent of voice.py's own
"only M/B/P closes the mouth" rule for ElevenLabs-aligned speech."""


class SongShow:
    """A song's precomputed mouth-open timeline and body-light levels,
    cached by `prep()` and consumed by `play()`.
    """

    def __init__(
        self,
        duration: float,
        open_intervals: list[tuple[float, float]],
        band_times: list[float],
        band_levels: dict[str, list[float]],
    ) -> None:
        self.duration = duration
        self.open_intervals = open_intervals
        self.band_times = band_times
        self.band_levels = band_levels

    def mouth_open_at(self, elapsed: float) -> bool:
        """Return whether the mouth should be open ``elapsed`` seconds into
        playback - same convention as voice.SpeechResult.mouth_open_at().
        """
        return any(start <= elapsed < end for start, end in self.open_intervals)

    def levels_at(self, elapsed: float) -> dict[str, float]:
        """Return each band's level as of ``elapsed`` seconds into playback -
        the most recent analysis sample at or before that time, same
        "latest known value" semantics equalizer.py's own live loop has
        between audio blocks and DDP sends.
        """
        i = max(bisect.bisect_right(self.band_times, elapsed) - 1, 0)
        return {name: values[i] for name, values in self.band_levels.items()}

    def to_json(self) -> dict:
        return {
            "duration": self.duration,
            "open_intervals": self.open_intervals,
            "band_times": self.band_times,
            "band_levels": self.band_levels,
        }

    @classmethod
    def from_json(cls, data: dict) -> SongShow:
        return cls(
            duration=data["duration"],
            open_intervals=[tuple(interval) for interval in data["open_intervals"]],
            band_times=data["band_times"],
            band_levels=data["band_levels"],
        )


def _run_demucs(song_path: Path, work_dir: Path) -> tuple[Path, Path]:
    """Split ``song_path`` into isolated vocal/instrumental stems under
    ``work_dir`` via Demucs (config.DEMUCS_MODEL, two-stem mode). Returns
    (vocals_wav, instrumental_wav). Pure local inference - no network
    calls, no API key, deterministic output - but the slow step (close to
    real-time on CPU; confirmed ~85s for a 2:48 song).
    """
    subprocess.run(
        [
            sys.executable,
            "-m",
            "demucs",
            f"--two-stems=vocals",
            "-n",
            config.DEMUCS_MODEL,
            "-o",
            str(work_dir),
            str(song_path),
        ],
        check=True,
    )
    stem_dir = work_dir / config.DEMUCS_MODEL / song_path.stem
    return stem_dir / "vocals.wav", stem_dir / "no_vocals.wav"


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


def _decode_to_pcm(path: Path, sample_rate: int) -> np.ndarray:
    """Decode ``path`` directly to a mono float32 PCM array at
    ``sample_rate`` via ffmpeg - the same raw format audio.AudioStream's
    own parec/arecord backends produce, so audio.BandAnalyzer can process
    it identically whether the samples came from a live capture or a file.
    """
    result = subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-f",
            "f32le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    return np.frombuffer(result.stdout, dtype=np.float32)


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


def _analyze_instrumental(instrumental_wav: Path) -> tuple[list[float], dict[str, list[float]]]:
    """Run audio.BandAnalyzer over the whole instrumental stem at once,
    block by block (config.BLOCK_SIZE samples at a time, same as
    equalizer.py's live loop processes one captured block at a time) -
    returns (sample_times, {band_name: [level, ...]}), one entry per
    block (~21ms apart at config.SAMPLE_RATE), for SongShow.levels_at()'s
    bisect lookup. A final partial block (fewer than BLOCK_SIZE samples)
    is dropped rather than padded - under 21ms of lost analysis right at
    the end, not worth the complexity.
    """
    samples = _decode_to_pcm(instrumental_wav, config.SAMPLE_RATE)
    analyzer = audio.BandAnalyzer()
    block_duration = config.BLOCK_SIZE / config.SAMPLE_RATE

    times: list[float] = []
    levels_over_time: dict[str, list[float]] = {name: [] for name in config.BAND_CONFIG}
    n_blocks = len(samples) // config.BLOCK_SIZE
    for i in range(n_blocks):
        block = samples[i * config.BLOCK_SIZE : (i + 1) * config.BLOCK_SIZE]
        levels = analyzer.process(block)
        times.append(i * block_duration)
        for name, level in levels.items():
            levels_over_time[name].append(level)
    return times, levels_over_time


def prep(song_path: Path, output_path: Path | None = None) -> None:
    """Run the full offline pipeline (Demucs -> Rhubarb -> band analysis)
    for ``song_path`` and write the resulting SongShow cache to
    ``output_path`` (default: ``song_path`` with its extension replaced by
    ``.show.json``).
    """
    output_path = output_path or song_path.with_suffix(".show.json")

    with tempfile.TemporaryDirectory() as work_dir_str:
        work_dir = Path(work_dir_str)

        # Demucs/Rhubarb write their own progress output directly to the
        # terminal, which otherwise interleaves oddly with these prints -
        # Python's own stdout is line-buffered by default when attached to
        # a terminal, but not guaranteed to flush before a subprocess's
        # own direct writes land.
        print(f"Separating vocals/instrumental ({config.DEMUCS_MODEL})...", flush=True)
        vocals_wav, instrumental_wav = _run_demucs(song_path, work_dir)

        print("Classifying mouth shapes (Rhubarb, acoustic-only)...", flush=True)
        vocals_for_rhubarb = work_dir / "vocals_for_rhubarb.wav"
        _decode_to_wav(vocals_wav, vocals_for_rhubarb, sample_rate=16000)
        open_intervals = _run_rhubarb(vocals_for_rhubarb, work_dir / "rhubarb_output.json")

        print("Analyzing instrumental for body-light levels...", flush=True)
        band_times, band_levels = _analyze_instrumental(instrumental_wav)

    duration = band_times[-1] + (config.BLOCK_SIZE / config.SAMPLE_RATE) if band_times else 0.0
    show = SongShow(duration, open_intervals, band_times, band_levels)
    output_path.write_text(json.dumps(show.to_json()))
    print(f"Wrote {output_path} ({duration:.1f}s, {len(open_intervals)} open intervals)")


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
    print(f"Song: {song_path} ({show.duration:.1f}s)")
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
                    levels = show.levels_at(elapsed)
                    if dry_run:
                        mouth = "open" if mouth_open else "closed"
                        eye = "open" if eye_open else "closed"
                        bars = " ".join(f"{name}:{levels[name]:.2f}" for name in levels)
                        print(f"t={elapsed:6.1f}s {bars} mouth:{mouth} eye:{eye}", end="\r")
                    else:
                        assert sender is not None
                        sender.send_frame(
                            equalizer.build_frame(layout, levels, eye_open, mouth_open, band_config, brightness)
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
        help="0-1 overall power cap on top of each band's own level (defaults to a dim 0.3).",
    )
    play_parser.add_argument(
        "--official-colors",
        action="store_true",
        help="Use each group's dominant color from the real show instead of config.BAND_CONFIG's hand-picked ones.",
    )
    play_parser.add_argument(
        "--dry-run", action="store_true", help="Print levels instead of sending DDP packets (song still plays aloud)."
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
