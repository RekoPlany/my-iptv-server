import re

import requests
from flask import Flask, Response, redirect, request

app = Flask(__name__)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


def extract_m3u8_ios_client(video_id):
    """وەرگرتنی بەستەری m3u8ی پەخشی ڕاستەوخۆ لە یوتیوب."""
    url = "https://www.youtube.com/youtubei/v1/player"
    payload = {
        "videoId": video_id,
        "context": {
            "client": {
                "clientName": "IOS",
                "clientVersion": "19.29.1",
                "deviceModel": "iPhone14,3",
                "osName": "iOS",
                "osVersion": "17.5.1.21F90",
                "hl": "en",
                "gl": "US",
            }
        },
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": (
            "com.google.ios.youtube/19.29.1 "
            "(iPhone14,3; U; CPU iOS 17_5_1 like Mac OS X; en_US)"
        ),
    }
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=10)
        if response.status_code != 200:
            return None
        data = response.json()
    except (requests.RequestException, ValueError):
        return None

    streaming_data = data.get("streamingData") or {}
    return streaming_data.get("hlsManifestUrl")


@app.route("/")
def index():
    return "IPTV server is running. Use /playlist.m3u or /live/<video_id>."


@app.route("/live/<video_id>")
def play_live(video_id):
    if not VIDEO_ID_RE.match(video_id):
        return "Error: invalid video id", 400
    m3u8_url = extract_m3u8_ios_client(video_id)
    if m3u8_url:
        return redirect(m3u8_url, code=302)
    return f"Error: Could not extract stream for '{video_id}'", 404


@app.route("/playlist.m3u")
def generate_playlist():
    host = request.host_url.rstrip("/")
    channels = [
        {
            "name": "Test Stream",
            "id": "test-stream",
            "url": "https://test-streams.mux.dev/x36xhzz/url_0/193039199_mp4_h264_aac_hd_7.m3u8",
        },
        {"name": "24/7 Live Stream", "id": "EEaLEQkPYAk"},
    ]
    lines = ["#EXTM3U"]
    for ch in channels:
        lines.append(
            f'#EXTINF:-1 tvg-id="{ch["id"]}" tvg-name="{ch["name"]}",{ch["name"]}'
        )
        lines.append(ch.get("url") or f"{host}/live/{ch['id']}")
    return Response("\n".join(lines) + "\n", content_type="audio/x-mpegurl; charset=utf-8")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
