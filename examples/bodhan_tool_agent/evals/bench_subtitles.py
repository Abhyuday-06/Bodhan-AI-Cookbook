"""Time the voice-note-to-subtitles tool chain (transcribe -> translate -> subtitles) with a fresh cache.

    python evals/bench_subtitles.py --audio sample_data/submission/voice_note/voice_note.wav \
        --language hi --target en --out runs/bench/latest [--src <src dir>] [--code-label <label>] [--fake]

``--src`` points at another copy of ``src/`` (for example an older commit extracted with
``git archive``) so the same script can time the baseline code. ``--fake`` runs offline against
``tests/fake_bodhan.py`` with published-style rate limits and 1 s latency, so it costs nothing.
Writes ``<out>/bench.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

RECIPE = Path(__file__).resolve().parents[1]

FAKE_LINES = [f"यह उपशीर्षक पंक्ति संख्या {chr(0x0915 + i)} है" for i in range(28)]


def _code_label(src: Path) -> str:
    try:
        sha = subprocess.run(["git", "-C", str(src), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(src), "status", "--porcelain", "--", "."], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return sha + ("-dirty" if dirty else "")


def _redact(obj, replacements: list[tuple[str, str]]):
    if isinstance(obj, dict):
        return {k: _redact(v, replacements) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, replacements) for v in obj]
    if isinstance(obj, str):
        for old, new in replacements:
            obj = obj.replace(old, new).replace(old.replace("\\", "/"), new)
        return obj
    return obj


async def bench(args: argparse.Namespace) -> dict:
    import httpx

    from bodhan_mcp import costs, tools
    from bodhan_mcp.bodhan_api import BodhanAPI
    from bodhan_mcp.config import Settings

    out = Path(args.out).resolve()
    settings = Settings.from_env()
    settings.cache_dir = out / "cache"
    settings.output_dir = out / "files"
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    audio = Path(args.audio).resolve() if args.audio else None
    fake_info = None
    transport = None
    if args.fake:
        sys.path.insert(0, str(RECIPE / "tests"))
        from fake_bodhan import FakeBodhan

        fake = FakeBodhan(parallel_limit=args.fake_parallel, rpm_limit=args.fake_rpm, window_s=60.0, latency_s=1.0,
                          collapse_newlines=True)
        settings.base_url = "https://api.bodhan.test"
        settings.keys = {m: "fake-key" for m in ("indic-transcribe", "indic-translate", "indic-speak", "indic-ocr")}
        audio = out / "fake_voice_note.wav"
        audio.write_bytes(fake.make_wav(FAKE_LINES))
        transport = httpx.MockTransport(fake.ahandler)
        fake_info = fake
    api = BodhanAPI(settings, costs.Ledger(), transport)
    rt = tools.Runtime(settings=settings, api=api)

    steps: dict[str, float] = {}
    t0 = time.monotonic()
    try:
        t = time.monotonic()
        tr = await tools.transcribe_audio(rt, str(audio), args.language, segment_max_seconds=8.0)
        steps["transcribe_audio"] = round(time.monotonic() - t, 3)
        t = time.monotonic()
        tt = await tools.translate_text(rt, args.target, input_path=tr.segments_path)
        steps["translate_text"] = round(time.monotonic() - t, 3)
        t = time.monotonic()
        sub = tools.make_subtitles(rt, tt.output_path)
        steps["make_subtitles"] = round(time.monotonic() - t, 3)
    finally:
        await api.aclose()
    total = round(time.monotonic() - t0, 3)

    result = {
        "label": out.name,
        "code": args.code_label or _code_label(Path(args.src)),
        "module": tools.__file__,
        "fake": bool(args.fake),
        "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "audio": str(audio),
        "language": args.language,
        "target": args.target,
        "steps_s": steps,
        "total_s": total,
        "segments": tr.segment_count,
        "audio_duration_s": tr.duration_s,
        "translate_api_requests": tt.api_requests,
        "translation_verification_passed": tt.verification.passed,
        "translation_issues": tt.verification.issues,
        "cue_count": sub.cue_count,
        "subtitle_path": sub.subtitle_path,
        "ledger": api.ledger.snapshot(),
        "rate_limit_stats": api.rate_limit_stats() if hasattr(api, "rate_limit_stats") else None,
    }
    if fake_info is not None:
        result["fake_server"] = {"rate_limited": fake_info.rate_limited, "max_inflight": fake_info.max_inflight,
                                 "parallel_limit": fake_info.parallel_limit, "rpm_limit": fake_info.rpm_limit}
    replacements = [(str(Path(args.src).resolve()), "<src>"), (str(RECIPE), "<recipe>")]
    return _redact(result, replacements)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--audio")
    ap.add_argument("--language", default="hi")
    ap.add_argument("--target", default="en")
    ap.add_argument("--out", required=True)
    ap.add_argument("--src", default=str(RECIPE / "src"), help="src directory whose bodhan_mcp package is timed")
    ap.add_argument("--code-label", help="label for the timed code (default: git short SHA of --src)")
    ap.add_argument("--fake", action="store_true", help="offline run against tests/fake_bodhan.py")
    ap.add_argument("--fake-parallel", type=int, default=2)
    ap.add_argument("--fake-rpm", type=int, default=20)
    args = ap.parse_args()
    if not args.fake and not args.audio:
        ap.error("--audio is required unless --fake is given")
    out = Path(args.out)
    if (out / "cache").exists():
        sys.exit(f"{out / 'cache'} already exists; benchmarks need a fresh cache. Pick a new --out.")
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(args.src).resolve()))
    result = asyncio.run(bench(args))
    (out / "bench.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("code", "steps_s", "total_s", "translate_api_requests", "translation_verification_passed")}))
    print(json.dumps(result["ledger"]))


if __name__ == "__main__":
    main()
