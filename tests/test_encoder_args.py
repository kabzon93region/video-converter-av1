"""V06: единый реестр энкодеров, presets и argv без shell/свободных аргументов."""

from __future__ import annotations

import ast
import os
import struct
import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vo_core import encoders  # noqa: E402
from vo_core import validation  # noqa: E402
import support  # noqa: E402


def _make_vr_side_data_fixture(source: Path, dest: Path) -> None:
    """Добавляет к MP4 синтетические st3d/sv3d — VR-метаданные для проверки.

    moov должен лежать после mdat (так у test_video/test.mp4), иначе сдвиг
    потребовал бы править stco; тест это проверяет явно.
    """
    data = bytearray(source.read_bytes())
    mdat = data.find(b"mdat")
    moov = data.find(b"moov", 40)
    if mdat < 0 or moov < mdat:
        raise AssertionError("тестовый MP4 должен иметь mdat перед moov")
    avc1 = data.find(b"avc1", moov)
    if avc1 < 0:
        raise AssertionError("в MP4 не найден avc1")
    child = avc1 - 4 + 86
    if data[child + 4:child + 8] != b"avcC":
        raise AssertionError("неожиданное начало дочерних боксов avc1")
    svhd = struct.pack(">I", 13) + b"svhd" + b"\0\0\0\0" + b"\0"
    prhd = struct.pack(">I", 24) + b"prhd" + b"\0\0\0\0" + struct.pack(">iii", 0, 0, 0)
    equi = struct.pack(">I", 28) + b"equi" + b"\0\0\0\0" + struct.pack(">IIII", 0, 0, 0, 0)
    proj = struct.pack(">I", 8 + len(prhd) + len(equi)) + b"proj" + prhd + equi
    sv3d = struct.pack(">I", 8 + len(svhd) + len(proj)) + b"sv3d" + svhd + proj
    st3d = struct.pack(">I", 13) + b"st3d" + b"\0\0\0\0" + bytes([2])
    payload = st3d + sv3d
    data[child:child] = payload
    for marker in (b"avc1", b"stsd", b"stbl", b"minf", b"mdia", b"trak", b"moov"):
        pos = data.find(marker, moov)
        if pos < 0:
            raise AssertionError(f"в MP4 не найден {marker!r}")
        size_pos = pos - 4
        old = struct.unpack(">I", data[size_pos:size_pos + 4])[0]
        data[size_pos:size_pos + 4] = struct.pack(">I", old + len(payload))
    dest.write_bytes(data)


def _tools():
    candidates = []
    if os.environ.get("VO_FFMPEG_DIR"):
        candidates.append(os.environ["VO_FFMPEG_DIR"])
    candidates.extend(["C:\\ffmpeg\\bin"])
    for candidate in candidates:
        if os.path.isdir(candidate):
            try:
                return encoders.discover_toolchain(explicit_dir=candidate)
            except encoders.ToolError:
                continue
    try:
        return encoders.discover_toolchain()
    except encoders.ToolError as ex:  # pragma: no cover
        raise unittest.SkipTest(f"FFmpeg/ffprobe недоступны: {ex}")


class EncoderArgsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = _tools()
        cls.source = str(Path(__file__).resolve().parent / "_work" / "in.mp4")
        # argv строится без чтения файла, но builder требует существующий вход.
        cls.tmp = PROJECT_ROOT / "tests" / "_work" / "encoder-args-in.mp4"
        cls.tmp.parent.mkdir(parents=True, exist_ok=True)
        cls.tmp.write_bytes(b"x" * 100)
        cls.source = str(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.tmp.unlink()
        except OSError:
            pass

    def _cmd(self, encoder, preset, crf, **kwargs):
        output = str(Path(self.source).with_name("out.mp4"))
        return encoders.build_ffmpeg_command(
            self.tools, self.source, output, encoder=encoder,
            preset=preset, crf=crf, **kwargs,
        )

    def test_side_data_adds_strict_unofficial(self):
        normal = self._cmd("libx264", "5", 23)
        self.assertNotIn("-strict", normal)
        guarded = self._cmd("libx264", "5", 23, strict_unofficial=True)
        self.assertIn("-strict", guarded)
        self.assertIn("unofficial", guarded)

    def test_color_metadata_is_restored_for_each_codec_family(self):
        hevc = self._cmd("libx265", "medium", 24,
                         color_metadata=("bt709", "bt709", "bt709"))
        self.assertIn("-bsf:v", hevc)
        self.assertIn("hevc_metadata=colour_primaries=1:transfer_characteristics=1:"
                      "matrix_coefficients=1", hevc)
        nvenc = " ".join(self._cmd("hevc_nvenc", "p4", 24,
                                   color_metadata=("bt709", "bt709", "bt709")))
        self.assertIn("hevc_metadata=colour_primaries=1", nvenc)
        h264 = " ".join(self._cmd("libx264", "medium", 23,
                                  color_metadata=("bt709", "bt709", "bt709")))
        self.assertIn("h264_metadata=colour_primaries=1", h264)
        av1 = " ".join(self._cmd("av1_nvenc", "p4", 30,
                                 color_metadata=("bt709", "bt709", "bt709")))
        self.assertIn("av1_metadata=color_primaries=1", av1)

    def test_conversion_passes_per_file_bitrate_target_to_validation(self):
        source = (PROJECT_ROOT / "vo_core" / "batch.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        convert = next(node for node in tree.body
                       if isinstance(node, ast.FunctionDef) and node.name == "convert_file")
        segment = ast.get_source_segment(source, convert) or ""
        self.assertIn("choose_bitrate_for_source(", segment)
        self.assertIn("target_bitrate_bps=bitrate_val * 1_000_000", segment)
        self.assertLess(segment.index("choose_bitrate_for_source("),
                        segment.index("target_bitrate_bps=bitrate_val * 1_000_000"),
                        "битрейт должен рассчитываться до проверки результата")

    def test_unknown_or_absent_color_metadata_adds_no_filter(self):
        self.assertNotIn("-bsf:v", self._cmd("libx265", "medium", 24))
        unknown = self._cmd("libx265", "medium", 24,
                            color_metadata=("unspecified", "reserved", None))
        self.assertNotIn("-bsf:v", unknown)
        self.assertNotIn("-bsf:v", self._cmd("libx265", "medium", 24,
                                             color_metadata=("bt709", "bt709", "bt709"),
                                             null_sink=True))

    def test_svt_enomem_retry_only_without_cancel(self):
        self.assertEqual(encoders.svtav1_retry_lp("libsvtav1", -12, 4, False), 3)
        self.assertIsNone(encoders.svtav1_retry_lp("libsvtav1", -1073741819, 3, False),
                          "access violation нельзя выдавать за ENOMEM")
        self.assertIsNone(encoders.svtav1_retry_lp("libsvtav1", -12, 4, True))
        self.assertIsNone(encoders.svtav1_retry_lp("libx265", -12, 4, False))
        self.assertIsNone(encoders.svtav1_retry_lp("libsvtav1", -12, 1, False))
        self.assertIsNone(encoders.svtav1_retry_lp("libsvtav1", 0, 4, False))

    def test_amf_uses_cqp_and_preset(self):
        cmd = self._cmd("hevc_amf", "4", 26)
        self.assertIn("-rc", cmd)
        self.assertIn("cqp", cmd)
        self.assertIn("-qp_i", cmd)
        self.assertIn("-qp_p", cmd)
        self.assertIn("-preset", cmd)
        self.assertNotIn("-crf", cmd)

    def test_access_violation_is_reported_separately(self):
        source = (PROJECT_ROOT / "vo_core" / "batch.py").read_text(encoding="utf-8")
        self.assertIn("0xC0000005", source)
        self.assertIn("access violation", source)
        self.assertIn("не обязательно ENOMEM", source)
        self.assertIn("0xC0000006", source)
        self.assertIn("STATUS_IN_PAGE_ERROR", source)

    def test_libaom_and_rav1e_use_real_help_options(self):
        for name, option in (("libaom-av1", "-cpu-used"), ("librav1e", "-speed")):
            text = encoders.encoder_help(self.tools.ffmpeg, name)
            self.assertIn(option, text)
            cmd = self._cmd(name, "6" if name == "libaom-av1" else "7", 30)
            self.assertIn(option, cmd)
            self.assertNotIn("-preset", cmd, f"{name}: -preset не поддерживается")
        self.assertNotIn("-crf", self._cmd("librav1e", "7", 30))

    def test_explicit_file_is_not_substituted_for_pair(self):
        self.assertIsNone(encoders._candidate_tool(self.tools.ffmpeg, "ffprobe.exe"))

    def test_real_help_lists_cpu_encoders(self):
        names = encoders.available_encoder_names(self.tools.ffmpeg)
        for name in ("libx264", "libx265", "libsvtav1", "libaom-av1"):
            self.assertIn(name, names)
        for name in ("libx264", "libx265", "libsvtav1"):
            text = encoders.encoder_help(self.tools.ffmpeg, name)
            self.assertIn("-preset", text)
            self.assertIn("-crf", text)

    def test_x264_numeric_preset_maps_to_name(self):
        cmd = self._cmd("libx264", 7, 23)
        self.assertIn("-preset", cmd)
        self.assertIn("slower", cmd)
        self.assertIn("-crf", cmd)
        self.assertIn("23", cmd)

    def test_x265_quality_and_bitrate_45m(self):
        quality = self._cmd("libx265", "medium", 24)
        self.assertIn("-crf", quality)
        self.assertIn("medium", quality)
        bitrate = self._cmd("libx265", "medium", 24, bitrate_mbps=45)
        self.assertIn("-b:v", bitrate)
        self.assertIn("45M", bitrate)
        self.assertIn("-preset", bitrate)
        self.assertIn("medium", bitrate)
        self.assertIn("-maxrate", bitrate)
        self.assertIn("49M", bitrate)
        self.assertIn("-bufsize", bitrate)
        self.assertIn("98M", bitrate)
        self.assertNotIn("-crf", bitrate)
        self.assertNotIn("-qp", bitrate)

    def test_bitrate_mode_ignores_invalid_crf(self):
        # В режиме -b:v CRF/CQ не участвует: 0 не должен давать ошибку.
        cmd = self._cmd("hevc_nvenc", "p5", 0, bitrate_mbps=32)
        self.assertIn("-b:v", cmd)
        self.assertIn("32M", cmd)
        self.assertIn("-rc", cmd)
        self.assertIn("cbr", cmd)
        self.assertNotIn("-maxrate", cmd)
        self.assertNotIn("-cq", cmd)
        self.assertNotIn("-crf", cmd)

    def test_bitrate_scales_linearly_by_height_from_4k(self):
        self.assertEqual(encoders.scale_bitrate_for_height(50, 3840), 50)
        self.assertEqual(encoders.scale_bitrate_for_height(50, 3584), 47)
        self.assertEqual(encoders.scale_bitrate_for_height(50, 2160), 28)
        self.assertEqual(encoders.scale_bitrate_for_height(50, 1080), 14)
        self.assertEqual(encoders.scale_bitrate_for_height(50, 720), 9)
        self.assertEqual(encoders.scale_bitrate_for_height(50, 4320), 56)
        self.assertEqual(encoders.scale_bitrate_for_height(50, None), 50)
        self.assertEqual(encoders.scale_bitrate_for_height(0, 1080), 0)

    def test_bitrate_uses_source_when_target_is_5mbps_higher(self):
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 20_000_000),
                         (20, "source"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 42_000_000),
                         (42, "source"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 42_500_000),
                         (47, "target"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 82_000_000),
                         (47, "target"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, None),
                         (47, "target"))

    def test_av1_source_adds_20_percent_but_respects_ceiling(self):
        kwargs = dict(source_codec="av1", target_codec="hevc_nvenc")
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 20_000_000, **kwargs),
                         (24, "av1_uplift"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 40_000_000, **kwargs),
                         (47, "av1_ceiling"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 82_000_000, **kwargs),
                         (47, "av1_ceiling"))
        self.assertEqual(encoders.choose_bitrate_for_source(50, 3584, 20_000_000,
                                                            source_codec="av1",
                                                            target_codec="libsvtav1"),
                         (20, "source"))

    def test_svt_numeric_preset_and_lp(self):
        cmd = self._cmd("libsvtav1", 8, 30, svtav1_lp=3)
        self.assertIn("8", cmd)
        joined = " ".join(cmd)
        self.assertIn("svtav1-params", joined)
        self.assertIn("lp=3", joined)

    def test_nvenc_cq_and_p1_p7(self):
        cmd = self._cmd("hevc_nvenc", "p5", 28)
        self.assertIn("-cq", cmd)
        self.assertIn("p5", cmd)
        self.assertNotIn("-crf", cmd)

    def test_qsv_global_quality(self):
        cmd = self._cmd("hevc_qsv", "4", 26)
        self.assertIn("-global_quality", cmd)
        self.assertNotIn("-crf", cmd)

    def test_mf_quality_uses_preset_not_universal_qp(self):
        cmd = self._cmd("hevc_mf", "65", 24)
        self.assertIn("-quality", cmd)
        self.assertIn("65", cmd)
        self.assertNotIn("-qp", cmd)
        self.assertNotIn("-crf", cmd)
        self.assertEqual(encoders.normalize_preset("hevc_mf", "63"), "63")

    def test_vaapi_not_promised_on_windows(self):
        with self.assertRaises(encoders.EncoderError):
            self._cmd("hevc_vaapi", "4", 26)

    def test_invalid_preset_and_quality_rejected(self):
        with self.assertRaises(encoders.EncoderError):
            self._cmd("libx264", "17", 23)
        with self.assertRaises(encoders.EncoderError):
            self._cmd("libx264", "medium", 500)

    def test_command_maps_all_streams_without_resize(self):
        cmd = self._cmd("libx265", "medium", 24)
        joined = " ".join(cmd)
        self.assertIn("-map 0:v:0", joined)
        self.assertIn("-map 0:a?", joined)
        self.assertIn("-map 0:s?", joined)
        self.assertIn("-c:a copy", joined)
        self.assertIn("-c:s copy", joined)
        self.assertNotIn("-vf", cmd)
        self.assertNotIn("-s", [part for part in cmd if part == "-s"])
        self.assertNotIn("-pix_fmt", cmd)
        self.assertIsInstance(cmd, tuple)
        self.assertTrue(os.path.isabs(cmd[0]))

    def test_relative_ffmpeg_rejected(self):
        bad = encoders.Toolchain("ffmpeg", "ffprobe", "", "")
        with self.assertRaises(encoders.ToolError):
            encoders.build_ffmpeg_command(bad, self.source, self.source, encoder="libx264",
                                           preset="fast", crf=23)

    def test_verify_available_encoder(self):
        encoders.verify_encoder_available(self.tools, "libx264")
        with self.assertRaises(encoders.EncoderError):
            encoders.verify_encoder_available(self.tools, "no-such-encoder")

    def test_toolchain_paths_are_absolute_and_versions_present(self):
        self.assertTrue(os.path.isabs(self.tools.ffmpeg))
        self.assertTrue(os.path.isabs(self.tools.ffprobe))
        self.assertIn("ffmpeg version", self.tools.ffmpeg_version)
        self.assertIn("ffprobe version", self.tools.ffprobe_version)
        shown = encoders.format_toolchain(self.tools)
        self.assertIn("ffmpeg:", shown)
        self.assertIn("ffprobe:", shown)

    def test_path_entries_do_not_include_cwd(self):
        from unittest import mock
        cwd = os.getcwd()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", cwd, self.tools.directory])}):
            entries = encoders._path_entries_without_cwd()
        self.assertNotIn(os.path.normcase(os.path.abspath(cwd)), [os.path.normcase(e) for e in entries])
        self.assertIn(os.path.normcase(os.path.abspath(self.tools.directory)),
                      [os.path.normcase(e) for e in entries])

    def test_relative_path_entries_are_rejected(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"PATH": "sub"}):
            self.assertEqual(encoders._path_entries_without_cwd(), [])

    def test_validation_does_not_search_relative_path(self):
        import tempfile
        from unittest import mock
        from vo_core import validation
        with tempfile.TemporaryDirectory(prefix="vo-path-audit-") as temp:
            fake = Path(temp) / "sub"
            fake.mkdir()
            (fake / "ffprobe.exe").write_bytes(b"x")
            old = os.getcwd()
            os.chdir(temp)
            try:
                with mock.patch.dict(os.environ, {"PATH": "sub", "VO_FFPROBE": ""}):
                    self.assertIsNone(validation._which_no_cwd("ffprobe"))
            finally:
                os.chdir(old)

    def test_discovery_with_only_cwd_rejected(self):
        with self.assertRaises(encoders.ToolError):
            encoders.discover_toolchain(path_entries=[os.getcwd()])


class EncoderIntegrationTest(unittest.TestCase):
    """Короткие реальные кодирования CPU HEVC/H.264 и 10-bit SBS с потоками."""

    @classmethod
    def setUpClass(cls):
        cls.tools = _tools()
        cls.work = support.new_work_dir("encoder-integration")

    @classmethod
    def tearDownClass(cls):
        support.cleanup_work_dir(cls.work)

    def _run(self, argv, timeout=120):
        completed = subprocess.run(
            [str(part) for part in argv], capture_output=True, text=True,
            timeout=timeout,
        )
        self.assertEqual(completed.returncode, 0,
                         f"rc={completed.returncode}\n{(completed.stderr or '')[-3000:]}")
        return completed

    def _input(self, name="in.mp4"):
        path = self.work / name
        if not path.exists():
            self._run([
                self.tools.ffmpeg, "-hide_banner", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "0.6", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
            ])
        return str(path)

    def test_vr_side_data_is_preserved_with_strict_unofficial(self):
        source = self.work / "vr-source.mp4"
        _make_vr_side_data_fixture(PROJECT_ROOT / "test_video" / "test.mp4", source)
        facts = validation.probe_media_file(str(source), ffprobe_path=self.tools.ffprobe)
        self.assertIn("Spherical Mapping", facts.side_data_types)
        self.assertIn("Stereo 3D", facts.side_data_types)

        output = self.work / "vr-result.mp4"
        cmd = encoders.build_ffmpeg_command(
            self.tools, str(source), str(output),
            encoder="libx264", preset="ultrafast", crf=23,
            strict_unofficial=True,
        )
        self._run(cmd)
        result = validation.probe_media_file(str(output), ffprobe_path=self.tools.ffprobe)
        self.assertIn("Spherical Mapping", result.side_data_types)
        self.assertIn("Stereo 3D", result.side_data_types)
        verdict = validation.validate_output(
            str(output), validation.expected_from_source(facts, "libx264"),
            ffprobe_path=self.tools.ffprobe,
        )
        self.assertTrue(verdict.ok, verdict.reason)

    def test_real_x265_quality_and_45m(self):
        for bitrate in (0, 45):
            output = self.work / f"x265_{bitrate}.mp4"
            cmd = encoders.build_ffmpeg_command(
                self.tools, self._input(), str(output),
                encoder="libx265", preset="ultrafast", crf=24,
                bitrate_mbps=bitrate,
            )
            self._run(cmd)
            facts = validation.probe_media_file(str(output), ffprobe_path=self.tools.ffprobe)
            self.assertEqual(facts.video_codec, "hevc")
            self.assertEqual((facts.width, facts.height), (320, 240))
            self.assertTrue(output.stat().st_size > 0)
            if bitrate:
                # Короткий синтетический клип не показателен для фактического ABR;
                # сам режим и аргумент -b:v проверяются unit-тестом.
                self.assertIsNotNone(facts.video_bitrate_bps)

    def test_real_color_metadata_reaches_hevc_bitstream(self):
        source = self.work / "color-src.mp4"
        self._run([
            self.tools.ffmpeg, "-hide_banner", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
            "-t", "0.4", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-colorspace", "bt709", str(source),
        ])
        output = self.work / "color-result.mp4"
        cmd = encoders.build_ffmpeg_command(
            self.tools, str(source), str(output),
            encoder="libx265", preset="ultrafast", crf=24,
            color_metadata=("bt709", "bt709", "bt709"),
        )
        self._run(cmd)
        facts = validation.probe_media_file(str(output), ffprobe_path=self.tools.ffprobe)
        self.assertEqual((facts.color_primaries, facts.color_transfer, facts.color_space),
                         ("bt709", "bt709", "bt709"),
                         "цветовые VUI-метки потеряны при перекодировании")

    def test_container_only_color_tags_survive_reencode(self):
        plain = self.work / "plain.mp4"
        self._run([
            self.tools.ffmpeg, "-hide_banner", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
            "-t", "0.4", "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=error", str(plain),
        ])
        container_only = self.work / "container-only.mp4"
        self._run([
            self.tools.ffmpeg, "-hide_banner", "-y", "-i", str(plain), "-c", "copy",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            str(container_only),
        ])
        source = validation.probe_media_file(str(container_only),
                                             ffprobe_path=self.tools.ffprobe)
        self.assertEqual((source.color_primaries, source.color_transfer, source.color_space),
                         ("bt709", "bt709", "bt709"))
        output = self.work / "container-only-result.mp4"
        cmd = encoders.build_ffmpeg_command(
            self.tools, str(container_only), str(output),
            encoder="libx265", preset="ultrafast", crf=24,
            color_metadata=(source.color_primaries, source.color_transfer, source.color_space),
        )
        self._run(cmd)
        facts = validation.probe_media_file(str(output), ffprobe_path=self.tools.ffprobe)
        self.assertEqual((facts.color_primaries, facts.color_transfer, facts.color_space),
                         ("bt709", "bt709", "bt709"),
                         "метки из контейнера потеряны в VUI результата")
        verdict = validation.validate_output(
            str(output), validation.expected_from_source(source, "libx265"),
            ffprobe_path=self.tools.ffprobe,
        )
        self.assertTrue(verdict.ok, verdict.reason)

    def test_real_10bit_sbs_two_audio_and_subtitles(self):
        sbs = self.work / "sbs.mkv"
        self._run([
            self.tools.ffmpeg, "-hide_banner", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
            "-filter_complex", "hstack=inputs=2",
            "-t", "0.5", "-pix_fmt", "yuv420p10le",
            "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=error", str(sbs),
        ])
        subtitle = self.work / "subs.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:00,400\nТест\n", encoding="utf-8")
        with_streams = self.work / "sbs_streams.mkv"
        self._run([
            self.tools.ffmpeg, "-hide_banner", "-y", "-i", str(sbs),
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100",
            "-i", str(subtitle),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-map", "3:s:0",
            "-t", "0.5", "-c:v", "copy", "-c:a", "aac", "-c:s", "copy", str(with_streams),
        ])
        source_facts = validation.probe_media_file(str(with_streams), ffprobe_path=self.tools.ffprobe)
        self.assertEqual((source_facts.width, source_facts.height), (320, 120))
        self.assertEqual(source_facts.bit_depth, 10)
        self.assertEqual(source_facts.audio_streams, 2)
        self.assertGreaterEqual(source_facts.subtitle_streams, 1)

        output = self.work / "converted.mkv"
        cmd = encoders.build_ffmpeg_command(
            self.tools, str(with_streams), str(output),
            encoder="libx265", preset="ultrafast", crf=24,
        )
        self._run(cmd)
        facts = validation.probe_media_file(str(output), ffprobe_path=self.tools.ffprobe)
        self.assertEqual((facts.width, facts.height), (320, 120))
        self.assertEqual(facts.bit_depth, 10, "10-bit не должен молча стать 8-bit")
        self.assertEqual(facts.audio_streams, 2, "потеряна аудиодорожка")
        self.assertGreaterEqual(facts.subtitle_streams, 1, "потеряны субтитры")


if __name__ == "__main__":
    unittest.main()
