import re
import time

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


# --- Pseudo-live channel -------------------------------------------------
# Videos are split into small HLS segments hosted outside this server.
# This route acts as the clock: from the current time it works out which
# segment is "on air" right now and returns a live playlist window, so
# every viewer sees the same point and the loop never stops. The player
# downloads the segments directly from the segment host; this server
# only returns a tiny text playlist.
CHANNEL_START = 1797724800  # 2026-12-20 00:00:00 UTC, loop start
# (segment URL, duration in seconds) in broadcast order.
# Kany u Xany ep.1 (345 segments, Archive items
# kany-u-xany-alqay-1 / -b / -c) then ep.2 (386 segments, items
# kany-u-xany-alqay-2 / -b / -c / -d); split over items for per-item
# upload queue limits.
CHANNEL_SEGMENTS = [
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg000.ts", 8.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg001.ts", 4.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg002.ts", 8.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg003.ts", 4.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg004.ts", 8.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg005.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg006.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg007.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg008.ts", 6.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg009.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg010.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg011.ts", 7.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg012.ts", 5.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg013.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg014.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg015.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg016.ts", 10.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg017.ts", 3.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg018.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg019.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg020.ts", 7.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg021.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg022.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg023.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg024.ts", 5.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg025.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg026.ts", 6.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg027.ts", 8.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg028.ts", 6.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg029.ts", 3.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg030.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg031.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg032.ts", 11.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg033.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg034.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg035.ts", 2.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg036.ts", 3.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg037.ts", 7.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg038.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg039.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg040.ts", 4.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg041.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg042.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg043.ts", 6.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg044.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg045.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg046.ts", 2.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg047.ts", 9.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg048.ts", 4.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1/channel-seg049.ts", 4.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg050.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg051.ts", 9.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg052.ts", 3.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg053.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg054.ts", 4.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg055.ts", 7.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg056.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg057.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg058.ts", 6.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg059.ts", 6.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg060.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg061.ts", 9.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg062.ts", 4.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg063.ts", 6.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg064.ts", 4.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg065.ts", 9.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg066.ts", 3.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg067.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg068.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg069.ts", 7.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg070.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg071.ts", 4.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg072.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg073.ts", 4.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg074.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg075.ts", 6.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg076.ts", 4.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg077.ts", 9.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg078.ts", 3.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg079.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg080.ts", 9.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg081.ts", 4.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg082.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg083.ts", 10.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg084.ts", 6.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg085.ts", 3.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg086.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg087.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg088.ts", 1.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg089.ts", 8.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg090.ts", 4.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg091.ts", 8.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg092.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg093.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg094.ts", 8.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg095.ts", 4.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg096.ts", 5.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg097.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg098.ts", 6.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg099.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg100.ts", 6.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg101.ts", 5.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg102.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg103.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg104.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg105.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg106.ts", 4.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg107.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg108.ts", 9.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg109.ts", 5.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg110.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg111.ts", 7.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg112.ts", 4.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg113.ts", 7.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg114.ts", 4.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg115.ts", 9.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg116.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg117.ts", 6.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg118.ts", 3.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg119.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg120.ts", 7.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg121.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg122.ts", 2.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg123.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg124.ts", 11.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg125.ts", 5.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg126.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg127.ts", 1.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg128.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg129.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg130.ts", 12.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg131.ts", 2.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg132.ts", 4.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg133.ts", 5.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg134.ts", 8.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg135.ts", 4.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg136.ts", 4.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg137.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg138.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg139.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg140.ts", 5.680000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg141.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg142.ts", 6.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg143.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg144.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg145.ts", 6.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg146.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg147.ts", 7.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg148.ts", 3.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg149.ts", 6.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg150.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg151.ts", 6.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg152.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg153.ts", 6.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg154.ts", 7.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg155.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg156.ts", 8.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg157.ts", 1.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg158.ts", 9.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg159.ts", 2.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg160.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg161.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg162.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg163.ts", 6.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg164.ts", 4.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg165.ts", 7.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg166.ts", 6.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg167.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg168.ts", 6.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg169.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg170.ts", 8.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg171.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg172.ts", 5.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg173.ts", 7.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg174.ts", 4.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg175.ts", 7.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg176.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg177.ts", 4.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg178.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg179.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg180.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg181.ts", 4.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg182.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg183.ts", 4.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg184.ts", 7.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg185.ts", 5.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg186.ts", 8.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg187.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg188.ts", 6.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg189.ts", 7.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg190.ts", 4.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg191.ts", 7.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg192.ts", 3.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg193.ts", 8.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg194.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg195.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg196.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-b/channel-seg197.ts", 7.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg198.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg199.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg200.ts", 4.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg201.ts", 7.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg202.ts", 7.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg203.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg204.ts", 4.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg205.ts", 7.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg206.ts", 7.680000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg207.ts", 2.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg208.ts", 10.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg209.ts", 1.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg210.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg211.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg212.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg213.ts", 5.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg214.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg215.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg216.ts", 5.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg217.ts", 8.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg218.ts", 5.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg219.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg220.ts", 4.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg221.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg222.ts", 8.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg223.ts", 4.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg224.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg225.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg226.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg227.ts", 7.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg228.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg229.ts", 7.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg230.ts", 6.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg231.ts", 3.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg232.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg233.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg234.ts", 8.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg235.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg236.ts", 9.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg237.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg238.ts", 3.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg239.ts", 4.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg240.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg241.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg242.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg243.ts", 8.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg244.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg245.ts", 4.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg246.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg247.ts", 8.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg248.ts", 9.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg249.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg250.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg251.ts", 3.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg252.ts", 6.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg253.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg254.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg255.ts", 9.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg256.ts", 3.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg257.ts", 7.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg258.ts", 4.040000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg259.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg260.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg261.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg262.ts", 4.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg263.ts", 10.680000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg264.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg265.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg266.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg267.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg268.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg269.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg270.ts", 3.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg271.ts", 6.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg272.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg273.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg274.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg275.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg276.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg277.ts", 7.160000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg278.ts", 4.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg279.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg280.ts", 4.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg281.ts", 7.480000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg282.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg283.ts", 7.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg284.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg285.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg286.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg287.ts", 6.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg288.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg289.ts", 9.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg290.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg291.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg292.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg293.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg294.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg295.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg296.ts", 3.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg297.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg298.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg299.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg300.ts", 5.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg301.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg302.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg303.ts", 4.880000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg304.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg305.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg306.ts", 7.360000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg307.ts", 6.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg308.ts", 9.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg309.ts", 0.400000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg310.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg311.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg312.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg313.ts", 4.680000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg314.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg315.ts", 9.760000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg316.ts", 3.600000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg317.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg318.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg319.ts", 7.560000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg320.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg321.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg322.ts", 4.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg323.ts", 7.440000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg324.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg325.ts", 3.240000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg326.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg327.ts", 10.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg328.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg329.ts", 2.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg330.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg331.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg332.ts", 6.800000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg333.ts", 4.520000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg334.ts", 6.640000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg335.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg336.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg337.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg338.ts", 9.080000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg339.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg340.ts", 8.120000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg341.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg342.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg343.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-1-c/channel-seg344.ts", 8.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg000.ts", 7.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg001.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg002.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg003.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg004.ts", 6.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg005.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg006.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg007.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg008.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg009.ts", 7.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg010.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg011.ts", 7.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg012.ts", 8.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg013.ts", 3.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg014.ts", 5.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg015.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg016.ts", 5.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg017.ts", 6.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg018.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg019.ts", 6.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg020.ts", 8.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg021.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg022.ts", 4.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg023.ts", 4.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg024.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg025.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg026.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg027.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg028.ts", 8.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg029.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg030.ts", 6.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg031.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg032.ts", 7.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg033.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg034.ts", 1.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg035.ts", 9.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg036.ts", 4.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg037.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg038.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg039.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg040.ts", 6.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg041.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg042.ts", 4.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg043.ts", 4.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg044.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg045.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg046.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg047.ts", 5.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg048.ts", 10.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg049.ts", 3.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg050.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg051.ts", 5.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg052.ts", 9.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg053.ts", 3.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg054.ts", 3.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg055.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg056.ts", 6.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg057.ts", 9.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg058.ts", 3.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg059.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg060.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg061.ts", 5.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg062.ts", 3.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg063.ts", 7.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg064.ts", 4.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg065.ts", 6.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg066.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg067.ts", 6.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg068.ts", 4.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg069.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg070.ts", 4.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg071.ts", 8.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg072.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg073.ts", 4.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg074.ts", 3.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg075.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg076.ts", 7.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg077.ts", 8.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg078.ts", 2.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg079.ts", 9.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg080.ts", 3.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg081.ts", 4.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg082.ts", 7.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg083.ts", 8.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg084.ts", 3.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg085.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg086.ts", 3.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg087.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg088.ts", 7.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg089.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg090.ts", 3.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg091.ts", 10.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg092.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg093.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg094.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg095.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg096.ts", 5.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg097.ts", 5.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg098.ts", 9.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg099.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg100.ts", 4.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2/channel-seg101.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg102.ts", 8.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg103.ts", 3.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg104.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg105.ts", 4.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg106.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg107.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg108.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg109.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg110.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg111.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg112.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg113.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg114.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg115.ts", 8.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg116.ts", 4.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg117.ts", 9.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg118.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg119.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg120.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg121.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg122.ts", 6.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg123.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg124.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg125.ts", 4.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg126.ts", 5.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg127.ts", 3.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg128.ts", 6.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-d/channel-seg129.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg130.ts", 9.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg131.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg132.ts", 5.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg133.ts", 4.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg134.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg135.ts", 10.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg136.ts", 3.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg137.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg138.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg139.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg140.ts", 9.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg141.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg142.ts", 6.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg143.ts", 2.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg144.ts", 8.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg145.ts", 5.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg146.ts", 6.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg147.ts", 9.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg148.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg149.ts", 1.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg150.ts", 5.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg151.ts", 6.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg152.ts", 5.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg153.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg154.ts", 9.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg155.ts", 1.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg156.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg157.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg158.ts", 6.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg159.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg160.ts", 12.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg161.ts", 3.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg162.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg163.ts", 7.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg164.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg165.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg166.ts", 6.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg167.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg168.ts", 6.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg169.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg170.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg171.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg172.ts", 6.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg173.ts", 11.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg174.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg175.ts", 8.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg176.ts", 3.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg177.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg178.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg179.ts", 5.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg180.ts", 7.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg181.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg182.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg183.ts", 4.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg184.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg185.ts", 11.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg186.ts", 6.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg187.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg188.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg189.ts", 2.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg190.ts", 7.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg191.ts", 5.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg192.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg193.ts", 7.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg194.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg195.ts", 9.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg196.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg197.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg198.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg199.ts", 5.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg200.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg201.ts", 7.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg202.ts", 5.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg203.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg204.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg205.ts", 6.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg206.ts", 9.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg207.ts", 5.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg208.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg209.ts", 9.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg210.ts", 3.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg211.ts", 2.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg212.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg213.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg214.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg215.ts", 8.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg216.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg217.ts", 6.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg218.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg219.ts", 7.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg220.ts", 4.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg221.ts", 5.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg222.ts", 7.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg223.ts", 7.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg224.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg225.ts", 8.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg226.ts", 3.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg227.ts", 3.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg228.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg229.ts", 11.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg230.ts", 4.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg231.ts", 3.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg232.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg233.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg234.ts", 5.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg235.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg236.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg237.ts", 5.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg238.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg239.ts", 10.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg240.ts", 2.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg241.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg242.ts", 8.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg243.ts", 3.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg244.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg245.ts", 4.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg246.ts", 6.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg247.ts", 9.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg248.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg249.ts", 5.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg250.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg251.ts", 3.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg252.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg253.ts", 8.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg254.ts", 3.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg255.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg256.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg257.ts", 6.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg258.ts", 6.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-b/channel-seg259.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg260.ts", 5.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg261.ts", 6.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg262.ts", 8.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg263.ts", 2.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg264.ts", 6.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg265.ts", 8.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg266.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg267.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg268.ts", 8.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg269.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg270.ts", 6.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg271.ts", 2.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg272.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg273.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg274.ts", 5.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg275.ts", 5.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg276.ts", 6.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg277.ts", 5.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg278.ts", 6.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg279.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg280.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg281.ts", 10.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg282.ts", 3.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg283.ts", 5.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg284.ts", 5.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg285.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg286.ts", 9.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg287.ts", 6.200000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg288.ts", 3.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg289.ts", 6.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg290.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg291.ts", 8.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg292.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg293.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg294.ts", 9.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg295.ts", 2.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg296.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg297.ts", 7.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg298.ts", 4.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg299.ts", 4.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg300.ts", 7.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg301.ts", 8.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg302.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg303.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg304.ts", 8.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg305.ts", 3.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg306.ts", 7.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg307.ts", 4.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg308.ts", 6.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg309.ts", 4.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg310.ts", 8.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg311.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg312.ts", 5.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg313.ts", 7.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg314.ts", 8.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg315.ts", 6.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg316.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg317.ts", 8.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg318.ts", 1.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg319.ts", 9.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg320.ts", 3.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg321.ts", 5.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg322.ts", 5.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg323.ts", 7.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg324.ts", 5.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg325.ts", 4.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg326.ts", 9.560000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg327.ts", 2.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg328.ts", 9.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg329.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg330.ts", 2.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg331.ts", 6.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg332.ts", 4.360000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg333.ts", 11.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg334.ts", 3.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg335.ts", 4.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg336.ts", 6.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg337.ts", 4.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg338.ts", 8.320000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg339.ts", 8.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg340.ts", 1.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg341.ts", 6.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg342.ts", 6.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg343.ts", 6.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg344.ts", 4.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg345.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg346.ts", 7.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg347.ts", 3.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg348.ts", 8.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg349.ts", 3.960000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg350.ts", 8.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg351.ts", 4.040000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg352.ts", 8.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg353.ts", 4.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg354.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg355.ts", 6.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg356.ts", 8.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg357.ts", 2.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg358.ts", 9.760000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg359.ts", 2.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg360.ts", 7.640000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg361.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg362.ts", 7.720000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg363.ts", 4.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg364.ts", 5.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg365.ts", 4.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg366.ts", 6.240000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg367.ts", 7.680000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg368.ts", 6.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg369.ts", 6.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg370.ts", 7.000000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg371.ts", 3.280000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg372.ts", 7.120000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg373.ts", 4.400000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg374.ts", 8.600000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg375.ts", 7.800000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg376.ts", 3.440000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg377.ts", 5.520000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg378.ts", 4.480000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg379.ts", 5.920000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg380.ts", 6.840000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg381.ts", 5.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg382.ts", 9.160000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg383.ts", 6.880000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg384.ts", 3.080000),
    ("https://archive.org/download/kany-u-xany-alqay-2-c/channel-seg385.ts", 5.320000),
]
CHANNEL_WINDOW = 4  # segments shown in the live playlist
# Segment indexes where a new video starts (timestamps reset there).
CHANNEL_DISCONTINUITY_AT = {0, 345}


@app.route("/channel.m3u8")
def channel_live():
    total = sum(duration for _name, duration in CHANNEL_SEGMENTS)
    elapsed = max(0.0, time.time() - CHANNEL_START)
    cycle = int(elapsed // total)
    position = elapsed - cycle * total
    # Index of the segment on air now.
    current = len(CHANNEL_SEGMENTS) - 1
    acc = 0.0
    for idx, (_name, duration) in enumerate(CHANNEL_SEGMENTS):
        if position < acc + duration:
            current = idx
            break
        acc += duration
    # Global sequence number of the current segment.
    current_seq = cycle * len(CHANNEL_SEGMENTS) + current
    first_seq = current_seq - (CHANNEL_WINDOW - 1)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{int(max(d for _n, d in CHANNEL_SEGMENTS)) + 1}",
        f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
    ]
    for seq in range(first_seq, current_seq + 1):
        idx = seq % len(CHANNEL_SEGMENTS)
        if idx in CHANNEL_DISCONTINUITY_AT and seq != first_seq:
            lines.append("#EXT-X-DISCONTINUITY")
        name, duration = CHANNEL_SEGMENTS[idx]
        lines.append(f"#EXTINF:{duration:.6f},")
        lines.append(name)
    response = Response(
        "\n".join(lines) + "\n",
        content_type="application/vnd.apple.mpegurl; charset=utf-8",
    )
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=3, stale-while-revalidate=6"
    response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=3, stale-while-revalidate=6"
    return response


@app.route("/channel-playlist.m3u")
def channel_playlist():
    host = request.host_url.rstrip("/")
    lines = [
        "#EXTM3U",
        '#EXTINF:-1 tvg-id="live-channel" tvg-name="KENI U XENI" tvg-logo="https://archive.org/download/kany-u-xany-alqay-1/keni-u-xeni-cover.jpg",KENI U XENI',
        f"{host}/channel.m3u8",
    ]
    return Response(
        "\n".join(lines) + "\n", content_type="audio/x-mpegurl; charset=utf-8"
    )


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
