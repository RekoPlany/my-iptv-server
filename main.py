import re

import requests
from flask import Flask, Response, redirect, request

app = Flask(__name__)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
VISITOR_DATA_RE = re.compile(r'"visitorData":"([^"]+)"')

# YouTube no longer returns an HLS manifest to the plain IOS client
# (it now requires a PO token). These clients still return
# streamingData.hlsManifestUrl for live streams; ios_producer needs
# no visitor data, the other two are tried with visitor data taken
# from the watch page.
CLIENTS = [
    {
        "name": "IOS_PRODUCER",
        "id": "92",
        "needs_visitor": False,
        "context": {
            "client": {
                "clientName": "IOS_PRODUCER",
                "clientVersion": "0.147.945",
                "deviceMake": "Apple",
                "deviceModel": "iPhone16,2",
                "osName": "iPhone",
                "osVersion": "18.3.2.22D82",
                "hl": "en",
            }
        },
        "user_agent": (
            "com.google.ios.youtubeproducer/0.147.945 "
            "(iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
        ),
    },
    {
        "name": "VISIONOS",
        "id": "101",
        "needs_visitor": True,
        "context": {
            "client": {
                "clientName": "VISIONOS",
                "clientVersion": "1.02",
                "deviceMake": "Apple",
                "deviceModel": "RealityDevice17,1",
                "osName": "visionOS",
                "osVersion": "26.5.23O471",
                "hl": "en",
            }
        },
        "user_agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/26.0 Safari/605.1.15"
        ),
    },
    {
        "name": "ANDROID_VR",
        "id": "28",
        "needs_visitor": True,
        "context": {
            "client": {
                "clientName": "ANDROID_VR",
                "clientVersion": "1.65.10",
                "deviceMake": "Oculus",
                "deviceModel": "Quest 3",
                "androidSdkVersion": 32,
                "osName": "Android",
                "osVersion": "12L",
                "hl": "en",
            }
        },
        "user_agent": (
            "com.google.android.apps.youtube.vr.oculus/1.65.10 "
            "(Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip"
        ),
    },
]


def fetch_visitor_data(video_id):
    try:
        response = requests.get(
            f"https://www.youtube.com/watch?v={video_id}",
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/15.5 Safari/605.1.15"
                ),
                "Accept-Language": "en-US",
            },
            timeout=10,
        )
        if response.status_code != 200:
            return None
        match = VISITOR_DATA_RE.search(response.text)
        return match.group(1) if match else None
    except requests.RequestException:
        return None


def extract_with_client(client, video_id, visitor_data=None):
    context = {"client": dict(client["context"]["client"])}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": client["user_agent"],
        "X-YouTube-Client-Name": client["id"],
        "X-YouTube-Client-Version": context["client"]["clientVersion"],
    }
    if visitor_data:
        context["client"]["visitorData"] = visitor_data
        headers["X-Goog-Visitor-Id"] = visitor_data
    try:
        response = requests.post(
            "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
            json={"videoId": video_id, "context": context},
            headers=headers,
            timeout=10,
        )
        if response.status_code != 200:
            return None, f"http_{response.status_code}", None
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        return None, "error", type(exc).__name__
    streaming_data = data.get("streamingData") or {}
    playability = data.get("playabilityStatus") or {}
    return (
        streaming_data.get("hlsManifestUrl"),
        playability.get("status"),
        playability.get("reason"),
    )


def extract_m3u8(video_id):
    """وەرگرتنی بەستەری m3u8ی پەخشی ڕاستەوخۆ لە یوتیوب."""
    visitor_data = None
    for client in CLIENTS:
        if client["needs_visitor"] and visitor_data is None:
            visitor_data = fetch_visitor_data(video_id)
            if not visitor_data:
                continue
        m3u8_url, _status, _reason = extract_with_client(
            client, video_id, visitor_data if client["needs_visitor"] else None
        )
        if m3u8_url:
            return m3u8_url
    return None


@app.route("/")
def index():
    return "IPTV server is running. Use /playlist.m3u or /live/<video_id>."


@app.route("/live/<video_id>")
def play_live(video_id):
    if not VIDEO_ID_RE.match(video_id):
        return "Error: invalid video id", 400
    m3u8_url = extract_m3u8(video_id)
    if m3u8_url:
        return redirect(m3u8_url, code=302)
    return f"Error: Could not extract stream for '{video_id}'", 404


@app.route("/diag/<video_id>")
def diag(video_id):
    if not VIDEO_ID_RE.match(video_id):
        return "Error: invalid video id", 400
    visitor_data = fetch_visitor_data(video_id)
    results = {"visitor_data": bool(visitor_data), "clients": {}}
    for client in CLIENTS:
        m3u8_url, status, reason = extract_with_client(
            client, video_id, visitor_data if client["needs_visitor"] else None
        )
        results["clients"][client["name"]] = {
            "status": status,
            "reason": reason,
            "hls": bool(m3u8_url),
        }
    return results


@app.route("/playlist.m3u")
def generate_playlist():
    host = request.host_url.rstrip("/")
    channels = [
        {"name": "Quran Live", "id": "Unw2ZvXk9eI"},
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
