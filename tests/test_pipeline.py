from contextlib import redirect_stdout
import importlib
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import av
from faster_whisper.audio import decode_audio

from search import process_file
from transcribe import transcribe_file

# Importing the downloader must not load a user's API credentials for a test.
with patch("dotenv.load_dotenv"):
    downloader = importlib.import_module("download")


class DownloadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="niilo22-download-")
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.multiple(
            downloader, DOWNLOAD_FOLDER=directory.name, VIDEOS_JSON=str(Path(directory.name) / "videos.json"),
            YT_API_KEY="test", YT_CHANNEL="test", get_cookie_args=lambda: [],
            resolve_yt_dlp_binary=lambda: "yt-dlp",
        ))

    def run_download(self, videos, statuses, run):
        downloader.write_videos_json({"videos": videos})
        youtube = Mock()
        youtube.videos.return_value.list.return_value.execute.return_value = {
            "items": [{"id": key, "snippet": {"liveBroadcastContent": value}} for key, value in statuses.items()]
        }
        output = StringIO()
        with (
            patch.object(downloader, "build", return_value=youtube),
            patch.object(downloader, "fetch_new_videos"),
            patch.object(downloader.subprocess, "run", side_effect=run),
            patch("sys.argv", ["download.py", "mp3"]),
            redirect_stdout(output),
        ):
            result = downloader.main()
        saved = downloader.read_videos_json()["videos"]
        return result, [v["downloaded"] for v in saved], output.getvalue()

    def test_skip_missing_and_unfinished_streams_but_download_replays_and_uploads(self):
        videos = [
            {"id": key, "name": "Ääni", "publishedAt": "2025-02-11T08:27:42Z", "downloaded": False}
            for key in ("stale", "live", "missing", "replay", "upload")
        ]
        videos.append({"id": "done", "name": "Already saved", "downloaded": True, "publishedAt": "2024-01-01T00:00:00Z"})
        statuses = {"stale": "upcoming", "live": "live", "replay": "none", "upload": "none"}
        attempted = []

        def download(cmd, **kwargs):
            attempted.append(cmd[-1].split("=")[-1])
            if any("player_client=android,web" in arg for arg in cmd):
                return SimpleNamespace(returncode=1, stderr="Requested format is not available")
            Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp3")).write_bytes(b"audio")
            return SimpleNamespace(returncode=0, stderr="")

        result, saved, output = self.run_download(videos, statuses, download)
        self.assertEqual(attempted, ["replay", "upload"])
        self.assertEqual(saved, [False, False, False, True, True, True])
        self.assertNotIn("Already saved", output)
        self.assertEqual(result, 0)

    def test_no_output_and_rate_limit_leave_downloads_pending(self):
        videos = [
            {"id": key, "name": key, "publishedAt": "2026-09-01T00:00:00Z", "downloaded": False}
            for key in ("no_file", "limited", "later")
        ]
        replies = [
            SimpleNamespace(returncode=0, stderr=""),
            SimpleNamespace(returncode=1, stderr="HTTP Error 429: Too Many Requests"),
        ]
        result, saved, output = self.run_download(videos, {v["id"]: "none" for v in videos}, replies)
        self.assertEqual(saved, [False, False, False])
        self.assertNotEqual(result, 0)
        self.assertIn("try again later", output.lower())

    def test_failed_availability_check_keeps_unchecked_videos_eligible(self):
        youtube = Mock()
        youtube.videos.return_value.list.return_value.execute.side_effect = [
            {"items": []}, OSError("offline")
        ]
        ids = [str(n) for n in range(51)]
        with redirect_stdout(StringIO()):
            unavailable = downloader.unavailable_video_ids(youtube, ids)
        self.assertEqual(unavailable, set(ids[:50]))


class PipelineTests(unittest.TestCase):
    # Five silent MPEG-1 Layer III frames at 48 kHz, 128 kbps (120 ms).
    SILENT_MP3 = (bytes.fromhex("ff fb 94 c0") + bytes(380)) * 5

    def test_mp3_mistaken_for_video_is_decoded_and_saved_once(self):
        open_media = av.open

        def misdetect(path, **kwargs):
            if not kwargs.get("format"):
                kwargs.update(format="rawvideo", options={"video_size": "16x16"})
            return open_media(path, **kwargs)

        def transcribe(audio, **kwargs):
            if isinstance(audio, str):
                audio = decode_audio(audio)
            self.assertEqual(audio.shape, (1920,))
            self.assertEqual(audio.dtype, "float32")
            word = SimpleNamespace(word="moi", start=0, end=0.12)
            return [SimpleNamespace(words=[word])], None

        with tempfile.TemporaryDirectory() as directory, patch("av.open", misdetect):
            path = Path(directory, "1700000000_20231114_test_id0002_Test.mp3")
            path.write_bytes(self.SILENT_MP3)
            progress = Path(directory, "progress.txt")
            args = (str(path), directory, str(progress), SimpleNamespace(transcribe=transcribe), set())
            self.assertTrue(transcribe_file(*args))
            self.assertFalse(transcribe_file(*args))
            self.assertEqual(progress.read_text().splitlines(), [path.name])
            transcript = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertEqual(transcript["words"], [{"word": "moi", "start": 0, "end": 0.12}])
            self.assertEqual(path.read_bytes(), self.SILENT_MP3)

    def test_transcription_and_local_search_preserve_underscore_video_id(self):
        with tempfile.TemporaryDirectory(prefix="niilo22-pipeline-test-") as directory:
            filename = "1700000000_20231114_test_id0002_Aamu_kahvi.mp3"
            Path(directory, filename).write_bytes(self.SILENT_MP3)
            model = SimpleNamespace(transcribe=lambda *args, **kwargs: ([SimpleNamespace(words=[SimpleNamespace(word="kahvi", start=30, end=31)])], None))
            self.assertTrue(transcribe_file(str(Path(directory, filename)), directory, str(Path(directory, "progress.txt")), model, set()))
            transcript = Path(directory, filename).with_suffix(".json")
            self.assertEqual(json.loads(transcript.read_text(encoding="utf-8"))["youtube_id"], "test_id0002")
            matches = process_file(transcript.name, directory, "kahvi", 100)
            self.assertEqual(matches[0]["video_id"], "test_id0002")
            self.assertEqual(matches[0]["video_name"], "Aamu_kahvi")
            self.assertEqual(matches[0]["start_time"], 30)

    def test_corrupt_metadata_is_not_treated_as_an_empty_archive(self):
        with tempfile.TemporaryDirectory(prefix="niilo22-pipeline-test-") as directory:
            path = Path(directory, "videos.json")
            path.write_text('{"videos":', encoding="utf-8")
            with patch.object(downloader, "VIDEOS_JSON", str(path)):
                with self.assertRaises(ValueError):
                    downloader.read_videos_json()
            self.assertEqual(path.read_text(encoding="utf-8"), '{"videos":')

    def test_failed_metadata_serialization_keeps_the_previous_file(self):
        with tempfile.TemporaryDirectory(prefix="niilo22-pipeline-test-") as directory:
            path = Path(directory, "videos.json")
            original = '{"videos": []}'
            path.write_text(original, encoding="utf-8")
            with patch.object(downloader, "VIDEOS_JSON", str(path)):
                with self.assertRaises(TypeError):
                    downloader.write_videos_json({"videos": [object()]})
            self.assertEqual(path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
