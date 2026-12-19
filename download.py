import os
import json
import subprocess
import shutil
import sys
from datetime import datetime, timezone
from dotenv import load_dotenv
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from pipeline_files import write_json_atomic

###############################################################################
#                            Environment & Globals
###############################################################################
load_dotenv()  # Load .env file

YT_API_KEY = os.getenv("YT_API_KEY", "").strip()
YT_CHANNEL = os.getenv("YT_CHANNEL", "").strip()

# If you want to override from .env:
DOWNLOAD_FOLDER = os.getenv("DOWNLOAD_FOLDER", "videos").strip()
VIDEOS_JSON = "videos.json"

###############################################################################
#                        Utility / Helper Functions
###############################################################################
def sanitize_filename(title: str) -> str:
    """
    Remove problematic characters for filenames and normalize spaces.
    """
    problematic_chars = '\\/:\"*?<>|'
    translation_table = str.maketrans({char: '-' for char in problematic_chars})
    sanitized = title.translate(translation_table)
    sanitized = " ".join(sanitized.split())  # normalize whitespace
    return sanitized


def read_videos_json() -> dict:
    """
    Read and return the data from videos.json if it exists, else return a default structure.
    The JSON structure we expect is:
      {
        "lastUpdated": "...",
        "videos": [
          {
            "id": "...",
            "name": "...",
            "publishedAt": "...",
            "downloaded": false
          },
          ...
        ]
      }
    """
    if not os.path.exists(VIDEOS_JSON):
        return {"lastUpdated": None, "videos": []}

    try:
        with open(VIDEOS_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        raise ValueError(f"Cannot read {VIDEOS_JSON}. Repair or restore the metadata file before downloading; existing data was not changed.") from None


def write_videos_json(data: dict):
    """
    Write updated data to videos.json (pretty-printed JSON).
    """
    data["lastUpdated"] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    write_json_atomic(VIDEOS_JSON, data, indent=4)


def video_already_in_db(videos_data: dict, video_id: str) -> bool:
    """
    Check if a video with this ID is already stored.
    """
    for v in videos_data["videos"]:
        if v["id"] == video_id:
            return True
    return False


def get_unix_timestamp_and_date_string(published_at: str):
    """
    Convert publishedAt string (2023-01-01T12:34:56Z) into:
      - Unix timestamp (int)
      - A date string in YYYYMMDD format
    """
    dt = datetime.strptime(published_at, '%Y-%m-%dT%H:%M:%SZ')
    unix_timestamp = int(dt.timestamp())
    date_string = dt.strftime('%Y%m%d')
    return unix_timestamp, date_string


def resolve_yt_dlp_binary() -> str:
    """
    Prefer a bundled yt-dlp binary from the workspace, then fall back to PATH.
    """
    workspace_dir = os.path.dirname(os.path.abspath(__file__))
    local_candidates = [
        os.path.join(workspace_dir, "yt-dlp.exe"),
        os.path.join(workspace_dir, "yt-dlp"),
    ]

    for candidate in local_candidates:
        if os.path.exists(candidate):
            return candidate

    resolved = shutil.which("yt-dlp")
    if resolved:
        return resolved

    raise FileNotFoundError("yt-dlp executable not found in the workspace or on PATH.")


def get_cookie_args() -> list[str]:
    """
    Use cookies.txt automatically when it exists in the workspace.
    """
    cookie_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    if os.path.exists(cookie_file):
        return ["--cookies", cookie_file]
    return []


def download_media(download_format: str, output_base: str, video_id: str):
    # Let yt-dlp choose the current YouTube clients and handle transient retries.
    template = os.path.join(DOWNLOAD_FOLDER, output_base).replace("%", "%%") + ".%(ext)s"
    cmd = [
        resolve_yt_dlp_binary(),
        "--no-playlist",
        "--match-filters", "!is_live",
        "--sleep-interval", "5",
        "--max-sleep-interval", "10",
        "--encoding", "utf-8",
        "--socket-timeout", "30",
        "--retries", "3",
        "--fragment-retries", "3",
        "--extractor-retries", "3",
        "-o", template,
        *get_cookie_args(),
    ]
    if download_format == "mp3":
        cmd.extend(["--extract-audio", "--audio-format", "mp3", "--audio-quality", "0"])
    else:
        cmd.extend(["-f", "bv*+ba/b", "--merge-output-format", "mp4"])
    cmd.append(f"https://www.youtube.com/watch?v={video_id}")
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")


###############################################################################
#                     1) Fetch Videos from YouTube API
###############################################################################
def get_channel_id(youtube, channel_name: str) -> str:
    """
    Attempt to resolve channel ID from a channel name or handle using:
      1) channels.list(forUsername=...)
      2) channels.list(id=...) [if there's an '@' handle, remove the '@']
      3) search.list(q=..., type=channel)
    """
    # 1) Try forUsername
    try:
        request = youtube.channels().list(
            part="id",
            forUsername=channel_name
        )
        response = request.execute()
        if response["items"]:
            return response["items"][0]["id"]
    except HttpError:
        pass

    # 2) Try id=...
    try:
        request = youtube.channels().list(
            part="id",
            id=channel_name.replace("@", "")
        )
        response = request.execute()
        if response["items"]:
            return response["items"][0]["id"]
    except HttpError:
        pass

    # 3) Fallback to search
    search_request = youtube.search().list(
        part="snippet",
        q=channel_name,
        type="channel",
        maxResults=1
    )
    search_response = search_request.execute()
    if search_response["items"]:
        return search_response["items"][0]["snippet"]["channelId"]

    raise ValueError(f"Could not find channel with name/handle: {channel_name}")


def fetch_new_videos(videos_data: dict, youtube):
    if not YT_API_KEY:
        print("ERROR: YouTube API key not found. Set YT_API_KEY in .env.")
        return

    if not YT_CHANNEL:
        print("ERROR: YouTube channel name/handle not found. Set YT_CHANNEL in .env.")
        return

    print(f"Fetching videos for channel: {YT_CHANNEL}")

    channel_id = get_channel_id(youtube, YT_CHANNEL)

    # Get the channel's 'uploads' playlist
    try:
        ch_request = youtube.channels().list(part="contentDetails", id=channel_id)
        ch_response = ch_request.execute()
        uploads_playlist_id = ch_response["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    except (HttpError, OSError, KeyError, IndexError):
        print("Could not load the uploads playlist. Using saved videos.")
        return

    new_videos = []
    next_page_token = None
    total_fetched = 0
    stop_fetching = False

    while True:
        try:
            req = youtube.playlistItems().list(
                part="snippet",
                playlistId=uploads_playlist_id,
                maxResults=50,
                pageToken=next_page_token
            )
            resp = req.execute()
            items = resp.get("items", [])

            # Process from newest to oldest in this batch
            for item in items:
                snippet = item["snippet"]
                vid_id = snippet["resourceId"]["videoId"]
                if video_already_in_db(videos_data, vid_id):
                    # We'll mark a flag, but still finish this page
                    stop_fetching = True
                else:
                    vid_title = snippet["title"]
                    published_at = snippet["publishedAt"]
                    new_videos.append({
                        "id": vid_id,
                        "name": vid_title,
                        "publishedAt": published_at,
                        "downloaded": False
                    })
                    total_fetched += 1

            # If there's no next page or we've encountered an old video, break
            next_page_token = resp.get("nextPageToken")
            if not next_page_token or stop_fetching:
                break

        except (HttpError, OSError):
            print("Could not finish checking for new uploads. Using saved videos.")
            return

    # Insert these new videos into our main data
    if new_videos:
        # Combine old + new, deduplicate, sort
        combined = videos_data["videos"] + new_videos
        combined_dict = {v["id"]: v for v in combined}
        combined_list = list(combined_dict.values())
        combined_list.sort(key=lambda x: x["publishedAt"])  # oldest first
        videos_data["videos"] = combined_list

        write_videos_json(videos_data)
        print(f"Fetched {total_fetched} new videos. Updated {VIDEOS_JSON}.")
    else:
        print("No new videos found.")


###############################################################################
#                      2) Download Videos (MP3 or MP4)
###############################################################################
def unavailable_video_ids(youtube, video_ids: list[str]) -> set[str]:
    """Recheck pending IDs each run so finished streams can become downloadable."""
    unavailable = set()
    if youtube is None:
        return unavailable

    for start in range(0, len(video_ids), 50):
        batch = video_ids[start:start + 50]
        try:
            response = youtube.videos().list(
                part="snippet", id=",".join(batch),
                fields="items(id,snippet/liveBroadcastContent)",
            ).execute()
        except (HttpError, OSError):
            print("Could not check the remaining livestreams. Checking each download instead.")
            break

        available = {
            item["id"] for item in response["items"]
            if item["snippet"].get("liveBroadcastContent") not in ("live", "upcoming")
        }
        unavailable.update(set(batch) - available)
    return unavailable


def has_media(output_base: str, download_format: str) -> bool:
    extensions = (".mp3",) if download_format == "mp3" else (".mp4", ".mkv", ".webm")
    for ext in extensions:
        path = os.path.join(DOWNLOAD_FOLDER, output_base + ext)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return True
    return False


def download_videos(videos_data: dict, download_format: str, youtube) -> int:
    os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)
    pending = [v for v in videos_data["videos"] if not v.get("downloaded")]
    pending.sort(key=lambda v: v["publishedAt"])
    unavailable = unavailable_video_ids(youtube, [v["id"] for v in pending])
    queue = [v for v in pending if v["id"] not in unavailable]
    print(f"{len(queue)} to download. Skipped {len(unavailable)} live, scheduled or unavailable videos.")

    completed = failed = 0
    for idx, vid in enumerate(queue, start=1):
        unix_ts, date_str = get_unix_timestamp_and_date_string(vid["publishedAt"])
        output_base = f"{unix_ts}_{date_str}_{vid['id']}_{sanitize_filename(vid['name'])}"
        if not has_media(output_base, download_format):
            print(f"[{idx}/{len(queue)}] {vid['name']}")
            result = download_media(download_format, output_base, vid["id"])
            if result.returncode or not has_media(output_base, download_format):
                error = result.stderr.lower()
                failed += 1
                if "http error 429" in error or "too many requests" in error or "not a bot" in error:
                    print("YouTube blocked further downloads. Progress is saved. Try again later.")
                    break
                if "live event will begin" in error:
                    print("This stream has not started yet.")
                elif "requested format is not available" in error:
                    print("No playable format is available for this video.")
                else:
                    print(f"Could not download {vid['id']}. It will be retried next time.")
                continue

        vid["downloaded"] = True
        write_videos_json(videos_data)
        completed += 1

    print(f"Completed {completed} of {len(queue)}. Failed {failed}.")
    return 1 if failed else 0


###############################################################################
#                                   main()
###############################################################################
def main():
    # 1) Load the current videos.json
    videos_data = read_videos_json()

    # 2) Fetch new videos from the YouTube channel
    print("=" * 60)
    youtube = build("youtube", "v3", developerKey=YT_API_KEY) if YT_API_KEY else None
    fetch_new_videos(videos_data, youtube)
    print("=" * 60)

    # 3) Ask user if they'd like to download mp3 or mp4, unless provided via argv.
    choice = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
    while choice not in ["mp3", "mp4"]:
        choice = input("Download format? (mp3/mp4): ").strip().lower()

    # 4) Download them from oldest to newest
    return download_videos(videos_data, choice, youtube)


if __name__ == "__main__":
    sys.exit(main())
