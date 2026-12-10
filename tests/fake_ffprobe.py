"""Управляемый «фальшивый ffprobe» для проверки таймаута и ошибок пробы."""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> int:
    mode = os.environ.get("FAKE_FFPROBE_MODE", "sleep")
    if mode == "sleep":
        time.sleep(float(os.environ.get("FAKE_FFPROBE_SLEEP", "30")))
        sys.stdout.write("{}")
        return 0
    if mode == "invalid":
        sys.stdout.write("not-a-json")
        return 0
    if mode == "fail":
        sys.stderr.write("fake-ffprobe: cannot open file\n")
        return 1
    if mode == "empty":
        sys.stdout.write("{}")
        return 0
    if mode == "facts":
        sys.stdout.write(json.dumps({
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 10, "height": 10}],
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        }))
        return 0
    sys.stderr.write(f"fake-ffprobe: unknown mode {mode!r}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
