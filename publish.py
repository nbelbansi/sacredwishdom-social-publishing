import os
import sys
import time
import glob
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

import boto3
import requests
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ---------- Config ----------
GRAPH_VERSION = "v27.0"
IG_USER_ID = os.environ["IG_USER_ID"]
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]

R2_ENDPOINT = os.environ["R2_ENDPOINT"]
R2_ACCESS_KEY_ID = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_ACCESS_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_BUCKET = os.environ["R2_BUCKET"]
R2_PUBLIC_BASE_URL = os.environ["R2_PUBLIC_BASE_URL"].rstrip("/")

YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]

R2_PREFIX = "sacredwishdom"
IST = timezone(timedelta(hours=5, minutes=30))


# ---------- R2 Helpers ----------
def get_r2_client():
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
    )


def upload_to_r2(s3, local_path: Path, key: str, content_type: str) -> str:
    s3.upload_file(
        str(local_path),
        R2_BUCKET,
        key,
        ExtraArgs={"ContentType": content_type},
    )
    return f"{R2_PUBLIC_BASE_URL}/{key}"


def delete_from_r2(s3, keys: list[str]):
    for key in keys:
        try:
            s3.delete_object(Bucket=R2_BUCKET, Key=key)
            print(f"[R2] Deleted {key}")
        except Exception as e:
            print(f"[R2] Warning deleting {key}: {e}")


# ---------- FFmpeg Video Builder ----------
def build_short_mp4(post_dir: Path, slides: list[Path], out_mp4: Path, sec_per_slide: int = 4):
    """Stitches slide PNGs (1080x1920) into a YouTube Short MP4."""
    list_file = post_dir / "slides.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for s in slides:
            f.write(f"file '{s.resolve()}'\n")
            f.write(f"duration {sec_per_slide}\n")
        # FFmpeg concat demuxer requires repeating the last frame
        f.write(f"file '{slides[-1].resolve()}'\n")

    audio_file = post_dir / "audio.mp3"
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file)]

    if audio_file.exists():
        cmd += ["-i", str(audio_file), "-shortest"]
    else:
        total_sec = len(slides) * sec_per_slide
        cmd += [
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", str(total_sec),
        ]

    cmd += [
        "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
               "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
        "-c:v", "libx264", "-r", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    print(f"[FFmpeg] Building {out_mp4.name} ...")
    subprocess.run(cmd, check=True)
    list_file.unlink(missing_ok=True)


# ---------- Instagram Publishing ----------
def _wait_for_container(base: str, creation_id: str, timeout_sec: int = 120):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        r = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{creation_id}",
            params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN},
            timeout=30,
        )
        r.raise_for_status()
        status = r.json().get("status_code")
        if status == "FINISHED":
            return
        if status == "ERROR":
            raise RuntimeError(f"IG container {creation_id} failed: {r.json()}")
        time.sleep(5)
    raise TimeoutError(f"IG container {creation_id} timed out.")


def publish_ig_carousel(image_urls: list[str], caption: str):
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{IG_USER_ID}"

    # 1. Create child containers
    child_ids = []
    for url in image_urls:
        r = requests.post(
            f"{base}/media",
            data={
                "image_url": url,
                "is_carousel_item": "true",
                "access_token": IG_ACCESS_TOKEN,
            },
            timeout=30,
        )
        r.raise_for_status()
        cid = r.json()["id"]
        _wait_for_container(base, cid)
        child_ids.append(cid)

    # 2. Create carousel parent container
    r = requests.post(
        f"{base}/media",
        data={
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
            "access_token": IG_ACCESS_TOKEN,
        },
        timeout=30,
    )
    r.raise_for_status()
    parent_id = r.json()["id"]
    _wait_for_container(base, parent_id)

    # 3. Publish
    r = requests.post(
        f"{base}/media_publish",
        data={"creation_id": parent_id, "access_token": IG_ACCESS_TOKEN},
        timeout=30,
    )
    r.raise_for_status()
    print(f"[IG] Published carousel: {r.json()}")


# ---------- YouTube Publishing ----------
def publish_youtube_short(video_path: Path, title: str, description: str, privacy: str = "public"):
    creds = Credentials(
        token=None,
        refresh_token=YT_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())

    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title[:100],
            "description": description,
            "tags": ["BhagavadGita", "SacredWisdom", "Spirituality", "Shorts"],
            "categoryId": "22",  # People & Blogs
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    print(f"[YT] Uploaded video ID: {resp.get('id')}")


# ---------- Main ----------
def main():
    date_str = sys.argv[1] if len(sys.argv) > 1 else datetime.now(IST).strftime("%Y-%m-%d")
    post_dir = Path("posts") / date_str
    if not post_dir.exists():
        print(f"No post folder found for {post_dir}. Nothing to publish.")
        return

    slides = sorted(
        [Path(p) for p in glob.glob(str(post_dir / "*.png")) + glob.glob(str(post_dir / "*.jpg"))]
    )
    if not slides:
        raise FileNotFoundError(f"No slide images (.png/.jpg) found in {post_dir}")

    caption = (post_dir / "caption.txt").read_text(encoding="utf-8").strip() if (post_dir / "caption.txt").exists() else ""
    title = (post_dir / "title.txt").read_text(encoding="utf-8").strip() if (post_dir / "title.txt").exists() else f"Sacred Wisdom | {date_str}"

    # 1. Upload slides to R2 and publish IG Carousel
    s3 = get_r2_client()
    uploaded_keys = []
    image_urls = []
    try:
        for slide in slides:
            ctype = "image/png" if slide.suffix.lower() == ".png" else "image/jpeg"
            key = f"{R2_PREFIX}/{date_str}/{slide.name}"
            url = upload_to_r2(s3, slide, key, ctype)
            uploaded_keys.append(key)
            image_urls.append(url)
            print(f"[R2] Uploaded {key}")

        publish_ig_carousel(image_urls, caption)
    finally:
        # Clean up temporary assets in R2
        delete_from_r2(s3, uploaded_keys)

    # 2. Build Short MP4 and upload to YouTube
    out_mp4 = post_dir / "short.mp4"
    if not out_mp4.exists():
        build_short_mp4(post_dir, slides, out_mp4)
    publish_youtube_short(out_mp4, title, caption)
    print(f"[DONE] Published {date_str} to Instagram & YouTube.")
if __name__ == "__main__":
    main()
