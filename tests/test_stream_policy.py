"""V06: политика контейнера/потоков до кодирования (fail-closed, без downconvert)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vo_core import encoders, validation  # noqa: E402


def _facts(**overrides):
    base = dict(
        format_name="mov,mp4", duration=10.0, video_codec="h264",
        width=1920, height=1080, pix_fmt="yuv420p", bit_depth=8,
        audio_streams=2, subtitle_streams=1,
        audio_codecs=("aac", "aac"), subtitle_codecs=("mov_text",),
    )
    base.update(overrides)
    return validation.MediaFacts(**base)


class StreamPolicyTest(unittest.TestCase):
    def test_mp4_two_audio_and_mov_text_allowed(self):
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(), "out.mp4", "libx265"))

    def test_mp4_subrip_subtitles_blocked_without_transcode(self):
        reason = encoders.stream_policy_reason(
            _facts(subtitle_codecs=("subrip",)), "out.mp4", "libx265")
        self.assertIn("субтитры", reason)
        self.assertIn("subrip", reason)

    def test_mp4_unsupported_audio_blocked(self):
        reason = encoders.stream_policy_reason(
            _facts(audio_codecs=("flac", "aac")), "out.mp4", "libx264")
        self.assertIn("аудио", reason)
        self.assertIn("flac", reason)

    def test_webm_rejects_h264_but_allows_av1_opus(self):
        self.assertIsNotNone(encoders.stream_policy_reason(
            _facts(), "out.webm", "libx264"))
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(video_codec="av1", audio_codecs=("opus",), subtitle_codecs=(),
                   subtitle_streams=0),
            "out.webm", "libsvtav1"))

    def test_unknown_bit_depth_blocks_all_encoders(self):
        unknown = _facts(pix_fmt=None, bit_depth=None)
        for encoder in ("libx265", "libsvtav1", "libx264", "hevc_nvenc", "hevc_mf"):
            with self.subTest(encoder=encoder):
                reason = encoders.stream_policy_reason(unknown, "out.mp4", encoder)
                self.assertIsNotNone(reason)
                self.assertIn("битность", reason)

    def test_unknown_audio_or_subtitle_codecs_block(self):
        no_audio = _facts(audio_codecs=(), audio_streams=2)
        self.assertIn("аудиокодеки", encoders.stream_policy_reason(no_audio, "out.mp4", "libx265"))
        no_subs = _facts(subtitle_codecs=(), subtitle_streams=1)
        self.assertIn("субтитр", encoders.stream_policy_reason(no_subs, "out.mp4", "libx265"))

    def test_10bit_blocked_for_8bit_mf(self):
        reason = encoders.stream_policy_reason(
            _facts(pix_fmt="yuv420p10le", bit_depth=10), "out.mp4", "hevc_mf")
        self.assertIn("10-bit", reason)
        self.assertIn("downconvert", reason)
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(pix_fmt="yuv420p10le", bit_depth=10), "out.mp4", "libx265"))

    def test_rotation_is_blocked_not_silently_rotated(self):
        reason = encoders.stream_policy_reason(
            _facts(rotation=90), "out.mp4", "libx265")
        self.assertIn("повёрнут", reason)

    def test_unknown_container_blocked(self):
        reason = encoders.stream_policy_reason(_facts(), "out.xyz", "libx264")
        self.assertIn("неизвестный контейнер", reason)

    def test_avi_and_flv_reject_incompatible_streams(self):
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(subtitle_streams=0, subtitle_codecs=(), audio_codecs=("mp3",)),
            "out.avi", "libx264"))
        self.assertIsNotNone(encoders.stream_policy_reason(
            _facts(subtitle_codecs=("subrip",)), "out.avi", "libx264"))
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(subtitle_streams=0, subtitle_codecs=(), audio_codecs=("aac",)),
            "out.flv", "libx264"))
        self.assertIsNotNone(encoders.stream_policy_reason(
            _facts(), "out.flv", "libx265"))

    def test_mkv_keeps_two_audio_and_subtitles(self):
        self.assertIsNone(encoders.stream_policy_reason(
            _facts(subtitle_codecs=("subrip",)), "out.mkv", "libx264"))


if __name__ == "__main__":
    unittest.main()
