import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from scripts.build_dataset import build_archive


class DatasetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "output"
        self.output.mkdir()
        self.archive = self.root / "dataset.tar.gz"
        self.metadata = self.root / "videos.json"
        self.metadata.write_bytes(b'{"videos":[{"id":"test_id0002"}]}')
        self.transcript = self.output / "1700000000_20231114_test_id0002_Päivää.json"

    def test_release_repairs_overlapping_batches_only_in_the_archive(self):
        original = json.dumps({"words": [
            {"word": "ky", "start": 1083.81, "end": 1083.81},
            {"word": "Siinä", "start": 1083.50, "end": 1083.78},
            {"word": "on", "start": 1083.78, "end": 1083.86},
            {"word": "kaksi", "start": 1083.86, "end": 1084.12},
        ]}).encode()
        self.transcript.write_bytes(original)
        self.assertEqual(build_archive(self.root, self.archive), (1, 2))
        with tarfile.open(self.archive, "r:gz") as archive:
            self.assertEqual(archive.extractfile("videos.json").read(), self.metadata.read_bytes())
            transcript = json.load(archive.extractfile(f"output/{self.transcript.name}"))
        self.assertEqual(transcript["words"], [
            {"word": "ky", "start": 1083.81, "end": 1083.81},
            {"word": "Siinä", "start": 1083.81, "end": 1083.81},
            {"word": "on", "start": 1083.81, "end": 1083.86},
            {"word": "kaksi", "start": 1083.86, "end": 1084.12},
        ])
        self.assertEqual(self.transcript.read_bytes(), original)

    def test_preserves_raw_transcripts_and_excludes_temporary_files(self):
        self.transcript.write_bytes(b'{ "words": [] }\r\n')
        (self.output / ".niilo22-leftover.tmp").write_bytes(b"partial")
        self.assertEqual(build_archive(self.root, self.archive), (0, 0))
        with tarfile.open(self.archive, "r:gz") as archive:
            name = f"output/{self.transcript.name}"
            self.assertEqual(archive.getnames(), ["videos.json", "output", name])
            self.assertEqual(archive.extractfile(name).read(), self.transcript.read_bytes())

    def test_invalid_times_stop_packaging_and_identify_the_file(self):
        for start, end in [(3, 2), (-1, 0), (False, 1), (0, 2_147_484), ("1", 2)]:
            with self.subTest(start=start, end=end):
                self.transcript.write_text(json.dumps({"words": [
                    {"word": "test", "start": start, "end": end}
                ]}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "test_id0002"):
                    build_archive(self.root, self.archive)
                self.archive.unlink(missing_ok=True)
