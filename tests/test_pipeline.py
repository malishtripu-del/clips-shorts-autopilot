from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config_loader import load_channels, load_config
from src.editor import (
    build_clip_subtitle_chunks,
    generate_ass_overlays,
    render_vertical_short,
)
from src.finder import (
    find_viral_clips,
    parse_json3_subtitles,
    parse_vtt_subtitles,
    resolve_output_language,
)
from src.models import ClipPlan, RenderedClip, SubtitleCue, VideoCandidate
from src.notifier import NtfyNotifier
from src.uploader import (
    _classify_upload_exception,
    build_final_metadata,
    upload_short,
)


def _probe_video_resolution(path: Path) -> tuple[int, int]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
    w, h = proc.stdout.strip().split("x")
    return int(w), int(h)


class ClipsAutopilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config()

    def test_configs_and_starter_channels_load(self) -> None:
        channels = load_channels()
        names = [c.name for c in channels]
        self.assertIn("IShowSpeed", names)
        self.assertIn("MrBeast", names)
        self.assertIn("Kai Cenat", names)
        self.assertIn("Evelone", names)
        self.assertTrue(self.config["affiliate"]["enabled"])
        self.assertEqual(self.config["gemini"]["model"], "gemini-3.5-flash-lite")

    def test_language_policy_en_us_for_us_creators(self) -> None:
        speed_vid = VideoCandidate(
            video_id="abc12345678",
            url="https://www.youtube.com/watch?v=abc12345678",
            title="IShowSpeed crazy stream",
            channel_name="IShowSpeed",
            channel_language="en",
            target_region="US",
            duration_sec=3600,
        )
        self.assertEqual(resolve_output_language(speed_vid, "en-US", self.config), "en-US")

        eu_vid = VideoCandidate(
            video_id="xyz12345678",
            url="https://www.youtube.com/watch?v=xyz12345678",
            title="Evelone stream",
            channel_name="Evelone",
            channel_language="auto",
            target_region="EU",
            duration_sec=7200,
        )
        self.assertEqual(resolve_output_language(eu_vid, "ru", self.config), "ru-RU")

    def test_vtt_and_json3_parsers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            vtt_path = tmp_dir / "sample.en.vtt"
            vtt_path.write_text(
                "WEBVTT\n\n"
                "00:00:01.000 --> 00:00:03.500\n"
                "Bro no way that just happened\n\n"
                "00:00:03.500 --> 00:00:06.000\n"
                "Bro no way that just happened chat look!\n",
                encoding="utf-8",
            )
            cues_vtt = parse_vtt_subtitles(vtt_path)
            self.assertEqual(len(cues_vtt), 2)
            self.assertEqual(cues_vtt[1].text, "chat look!")

            json3_path = tmp_dir / "sample.en.json3"
            json3_path.write_text(
                json.dumps(
                    {
                        "events": [
                            {"tStartMs": 1000, "dDurationMs": 2000, "segs": [{"utf8": "Wait for it"}]},
                            {"tStartMs": 3200, "dDurationMs": 2500, "segs": [{"utf8": "OH MY GOD!"}]},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cues_json3 = parse_json3_subtitles(json3_path)
            self.assertEqual(len(cues_json3), 2)
            self.assertEqual(cues_json3[0].text, "Wait for it")

    def test_affiliate_metadata_and_dry_run_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dummy_mp4 = Path(tmp) / "clip.mp4"
            dummy_mp4.write_bytes(b"0" * 20000)

            plan = ClipPlan(
                start=10.0,
                end=38.0,
                hook_text="Wait for his reaction...",
                title="IShowSpeed broke his setup live",
                description="Unbelievable stream moment!",
                tags=["IShowSpeed", "Funny", "Stream"],
                viral_score=9,
                language="en-US",
            )
            rendered = RenderedClip(
                video_id="dQw4w9WgXcQ",
                channel_name="IShowSpeed",
                source_title="Live Stream VOD",
                clip_index=1,
                file_path=dummy_mp4,
                duration_sec=28.0,
                plan=plan,
            )

            meta = build_final_metadata(rendered, self.config)
            self.assertIn("#Shorts", meta["snippet"]["title"])
            self.assertIn("Link in channel bio", meta["snippet"]["description"])
            self.assertEqual(meta["snippet"]["defaultAudioLanguage"], "en-US")

            notifier = NtfyNotifier(topic="")
            res = upload_short(rendered, self.config, notifier, dry_run=True)
            self.assertEqual(res.status, "dry_run")
            self.assertTrue(res.dry_run)
            self.assertIsNone(res.youtube_video_id)

    def test_self_healing_error_classification(self) -> None:
        class FakeResp:
            def __init__(self, status: int) -> None:
                self.status = status

        class FakeHttpError(Exception):
            def __init__(self, status: int, content: bytes) -> None:
                super().__init__(f"HTTP {status}")
                self.resp = FakeResp(status)
                self.content = content

        transient_codes = {429, 500, 502, 503, 504}
        is_trans, code, _ = _classify_upload_exception(FakeHttpError(503, b"{}"), transient_codes)
        self.assertTrue(is_trans)
        self.assertEqual(code, "HTTP_503")

        quota_body = json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}]}}).encode()
        is_trans, code, _ = _classify_upload_exception(FakeHttpError(403, quota_body), transient_codes)
        self.assertFalse(is_trans)
        self.assertEqual(code, "quotaExceeded")

        is_trans, code, _ = _classify_upload_exception(RuntimeError("invalid_grant: Token expired"), transient_codes)
        self.assertFalse(is_trans)
        self.assertEqual(code, "invalid_grant")

    def test_ukrainian_ntfy_report_payload(self) -> None:
        notifier = NtfyNotifier(topic="test-topic-ua")
        with patch("src.notifier.requests.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            ok = notifier.send_critical_alert("quotaExceeded", "Daily limit reached")
            self.assertTrue(ok)
            sent_json = mock_post.call_args.kwargs["json"]
            self.assertEqual(sent_json["topic"], "test-topic-ua")
            self.assertIn("Критична помилка", sent_json["title"])
            self.assertIn("Вичерпано денну квоту", sent_json["message"])

    def test_real_ffmpeg_vertical_9x16_render_blur_and_split(self) -> None:
        """Справжній енд-ту-енд тест рендеру 9:16 через FFmpeg (blur_bg та split)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_video = tmp_dir / "source_16x9.mp4"

            # Генеруємо 6-секундне тестове 16:9 відео з аудіосигналом
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=1280x720:rate=30:duration=6",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=6",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(src_video),
                ],
                check=True,
                timeout=60,
            )

            video = VideoCandidate(
                video_id="testvid1234",
                url="https://www.youtube.com/watch?v=testvid1234",
                title="Synthetic 16:9 Test Stream",
                channel_name="IShowSpeed",
                channel_language="en",
                target_region="US",
                duration_sec=6,
            )
            cues = [
                SubtitleCue(start=0.2, end=2.8, text="Bro wait for what happens next chat"),
                SubtitleCue(start=3.0, end=5.5, text="No way he actually did that"),
            ]
            chunks = build_clip_subtitle_chunks(cues, 0.0, 6.0, max_words=4)
            self.assertGreaterEqual(len(chunks), 3)

            ass_preview = tmp_dir / "preview.ass"
            generate_ass_overlays(ass_preview, 6.0, "Wait for his reaction...", chunks, self.config)
            ass_content = ass_preview.read_text(encoding="utf-8")
            self.assertIn("Wait for his reaction...", ass_content)
            self.assertIn("AffiliateCTA", ass_content)

            plan = ClipPlan(
                start=0.0,
                end=6.0,
                hook_text="Wait for his reaction...",
                title="He lost his mind live on stream #Shorts",
                description="Crazy clip! #Shorts",
                tags=["Shorts", "Funny"],
                viral_score=9,
                language="en-US",
            )

            # 1) Тест blur_bg
            cfg_blur = json.loads(json.dumps(self.config))
            cfg_blur["editor"]["layout_mode"] = "blur_bg"
            rendered_blur = render_vertical_short(
                source_clip_path=src_video,
                video=video,
                clip_plan=plan,
                cues=cues,
                clip_index=1,
                work_dir=tmp_dir / "work_blur",
                output_dir=tmp_dir / "out_blur",
                config=cfg_blur,
                actual_segment_start=0.0,
            )
            self.assertTrue(rendered_blur.file_path.exists())
            self.assertEqual(_probe_video_resolution(rendered_blur.file_path), (1080, 1920))

            # 2) Тест split
            cfg_split = json.loads(json.dumps(self.config))
            cfg_split["editor"]["layout_mode"] = "split"
            rendered_split = render_vertical_short(
                source_clip_path=src_video,
                video=video,
                clip_plan=plan,
                cues=cues,
                clip_index=2,
                work_dir=tmp_dir / "work_split",
                output_dir=tmp_dir / "out_split",
                config=cfg_split,
                actual_segment_start=0.0,
            )
            self.assertTrue(rendered_split.file_path.exists())
            self.assertEqual(_probe_video_resolution(rendered_split.file_path), (1080, 1920))

    def test_mock_finder_produces_valid_clip(self) -> None:
        video = VideoCandidate(
            video_id="mockvid1234",
            url="https://www.youtube.com/watch?v=mockvid1234",
            title="MrBeast Challenge",
            channel_name="MrBeast",
            channel_language="en",
            target_region="US",
            duration_sec=600,
        )
        cues = [SubtitleCue(start=15.0, end=45.0, text="Let's go!")]
        clips = find_viral_clips(video, cues, "en", [], self.config, use_mock=True)
        self.assertEqual(len(clips), 1)
        self.assertGreaterEqual(clips[0].duration_sec, 20.0)
        self.assertLessEqual(clips[0].duration_sec, 50.0)
        self.assertEqual(clips[0].language, "en-US")


if __name__ == "__main__":
    unittest.main()
