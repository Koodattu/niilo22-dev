"""Build the import archive without modifying the local transcripts."""

import io
import json
from pathlib import Path
import sys
import tarfile


def prepare_transcript(path: Path) -> tuple[bytes, int]:
    data = path.read_bytes()
    try:
        transcript = json.loads(data)
    except ValueError as error:
        raise ValueError(f"Check the JSON in {path.name}.") from error

    if not isinstance(transcript, dict) or not isinstance(transcript.get("words"), list):
        raise ValueError(f"Expected a list of words in {path.name}.")

    previous = 0
    corrected = 0
    for index, word in enumerate(transcript["words"], 1):
        if not isinstance(word, dict) or not isinstance(word.get("word"), str):
            raise ValueError(f"Check word {index} in {path.name}.")
        start, end = word.get("start"), word.get("end")
        if (
            type(start) not in (int, float)
            or type(end) not in (int, float)
            or not 0 <= start <= end <= 2_147_483
        ):
            raise ValueError(f"Check the timestamps for word {index} in {path.name}.")

        # Whisper batches can overlap. Keep the spoken order and only move
        # starts that go backwards, matching the importer's chronological check.
        if start < previous:
            word["start"] = previous
            word["end"] = max(end, previous)
            corrected += 1
        previous = word["start"]

    # The importer hashes the raw JSON, so avoid reformatting unchanged files.
    if corrected:
        data = json.dumps(transcript, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    return data, corrected


def build_archive(root: Path, destination: Path) -> tuple[int, int]:
    output = root / "output"
    metadata = root / "videos.json"
    if metadata.is_symlink() or output.is_symlink():
        raise ValueError("Use a local videos.json file and output directory for publishing.")
    files = sorted(path for path in output.iterdir() if path.suffix == ".json")
    if not files:
        raise ValueError("No transcript files found in output/.")

    corrected_files = corrected_words = 0
    with tarfile.open(destination, "x:gz", format=tarfile.PAX_FORMAT, compresslevel=3) as archive:
        archive.add(metadata, arcname="videos.json", recursive=False)
        archive.add(output, arcname="output", recursive=False)
        for path in files:
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Expected a regular transcript file at {path}.")
            data, corrected = prepare_transcript(path)
            if corrected:
                corrected_files += 1
                corrected_words += corrected
            entry = tarfile.TarInfo(f"output/{path.name}")
            entry.mtime = int(path.stat().st_mtime)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return corrected_files, corrected_words


if __name__ == "__main__":
    try:
        files, words = build_archive(Path(__file__).resolve().parents[1], Path(sys.argv[1]))
    except (OSError, ValueError, tarfile.TarError) as error:
        sys.exit(str(error))
    if files:
        print(f"Adjusted {words} word timings in {files} archived transcripts. Local files are unchanged.")
