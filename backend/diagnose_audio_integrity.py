"""Local-only audio integrity diagnostic; never contacts Disband."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import main


def _probe_audio(path: Path) -> dict | None:
    """Return compact FFprobe metadata when FFprobe is installed and succeeds."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=format_name,duration,size:stream=codec_name,sample_rate,channels,bit_rate",
                "-of", "json", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def diagnose(path: Path) -> dict:
    """Hash the file and the exact bounded bytes used by the endpoint."""
    path = path.resolve(strict=True)
    stored_size = path.stat().st_size
    prepared_bytes = main._read_audio_bytes_for_submission(path)
    result = main._audio_integrity(path, prepared_bytes)
    return {
        "file": path.name,
        "file_size_bytes": stored_size,
        "prepared_size_bytes": len(prepared_bytes),
        "within_separation_size_limit": stored_size <= main.MAX_UPLOAD_SIZE,
        **result,
        "ffprobe": _probe_audio(path),
    }


def main_cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio_file", type=Path, help="Local audio file to inspect")
    args = parser.parse_args()
    try:
        report = diagnose(args.audio_file)
    except (OSError, ValueError) as error:
        print(f"Could not inspect audio file: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["matches"] and report["within_separation_size_limit"] else 1


if __name__ == "__main__":
    raise SystemExit(main_cli())
