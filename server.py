"""Private Alexa skill server: plays YouTube audio on an Echo over Wi-Fi.

Run on an always-on computer on the SAME home network as your Echo.
  pip install -U yt-dlp      (+ install deno, see SETUP.md)
  python server.py           (listens on port 8080)
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yt_dlp

import time
import urllib.request

PORT = int(os.environ.get("PORT", "8080"))
# Cloud mode: set PUBLIC_URL (e.g. https://you-tube-player.hf.space) and audio is
# streamed THROUGH this server (needed because YouTube links are IP-locked).
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
SKILL_ID = os.environ.get("SKILL_ID", "")  # optional: lock to your skill
MAX_QUEUE = 25

_YDL_BASE = {"quiet": True, "no_warnings": True, "noplaylist": False}
COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
if os.environ.get("YT_COOKIES") and not os.path.exists(COOKIES):
    COOKIES = "/tmp/cookies.txt"
    with open(COOKIES, "w") as f:
        f.write(os.environ["YT_COOKIES"])
if os.path.exists(COOKIES):  # optional: use your Premium login
    _YDL_BASE["cookiefile"] = COOKIES


# ---------------- YouTube helpers ----------------
def search_queue(query):
    """Find best match for query, then build a 'Mix' radio queue from it."""
    with yt_dlp.YoutubeDL({**_YDL_BASE, "extract_flat": True}) as ydl:
        res = ydl.extract_info(f"ytsearch1:{query} song", download=False)
        entries = res.get("entries") or []
        if not entries:
            return [], None
        first = entries[0]["id"]
        title = entries[0].get("title", query)
        ids = [first]
        try:
            mix = ydl.extract_info(
                f"https://www.youtube.com/watch?v={first}&list=RD{first}", download=False)
            for e in mix.get("entries") or []:
                if e and e.get("id") and e["id"] not in ids:
                    ids.append(e["id"])
                if len(ids) >= MAX_QUEUE:
                    break
        except Exception as ex:  # mix is a bonus; single song still plays
            print("mix failed:", ex, file=sys.stderr)
    return ids, title


_cache = {}  # video_id -> (expires, url, title, headers)


def resolve(video_id):
    hit = _cache.get(video_id)
    if hit and hit[0] > time.time():
        return hit[1:]
    opts = {**_YDL_BASE, "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio",
            "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    out = (info["url"], info.get("title", ""), info.get("http_headers") or {})
    _cache[video_id] = (time.time() + 3 * 3600, *out)
    return out


def audio_url(video_id):
    url, title, _ = resolve(video_id)
    if PUBLIC_URL:
        return f"{PUBLIC_URL}/stream/{video_id}.m4a", title
    return url, title


# token = "<index>|id1,id2,..."
def make_token(idx, ids):
    return f"{idx}|{','.join(ids)}"


def parse_token(tok):
    try:
        idx, ids = tok.split("|", 1)
        return int(idx), ids.split(",")
    except Exception:
        return None, None


# ---------------- Alexa responses ----------------
def resp(speech=None, directives=None, end=True, reprompt=None):
    r = {"shouldEndSession": end}
    if speech:
        r["outputSpeech"] = {"type": "PlainText", "text": speech}
    if reprompt:
        r["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    if directives:
        r["directives"] = directives
    return {"version": "1.0", "response": r}


def play_directive(idx, ids, behavior="REPLACE_ALL", offset=0, prev_token=None):
    url, title = audio_url(ids[idx])
    stream = {"url": url, "token": make_token(idx, ids), "offsetInMilliseconds": offset}
    if behavior == "ENQUEUE":
        stream["expectedPreviousToken"] = prev_token
    return {"type": "AudioPlayer.Play", "playBehavior": behavior,
            "audioItem": {"stream": stream,
                          "metadata": {"title": title, "subtitle": "YouTube"}}}, title


STOP = {"type": "AudioPlayer.Stop"}


def play_at(idx, ids, offset=0, speak=True):
    """Try idx, skipping unplayable videos."""
    for i in range(idx, min(idx + 5, len(ids))):
        try:
            d, title = play_directive(i, ids, offset=offset if i == idx else 0)
            return resp(f"Playing {title}" if speak else None, [d])
        except Exception as ex:
            print("resolve failed", ids[i], ex, file=sys.stderr)
    return resp("Sorry, I couldn't play that." if speak else None)


# ---------------- Request routing ----------------
def handle(body):
    req = body.get("request", {})
    rtype = req.get("type", "")
    ap = body.get("context", {}).get("AudioPlayer", {})
    cur_idx, cur_ids = parse_token(ap.get("token", ""))
    offset = ap.get("offsetInMilliseconds", 0)
    speak = not rtype.startswith("PlaybackController")

    intent = req.get("intent", {}).get("name") if rtype == "IntentRequest" else None
    cmd = rtype.split(".")[-1] if rtype.startswith("PlaybackController") else None

    if rtype == "LaunchRequest":
        return resp("What should I play?", end=False, reprompt="Say, play, and a song or artist.")

    if intent == "PlayIntent":
        q = (req["intent"].get("slots", {}).get("query", {}) or {}).get("value")
        if not q:
            return resp("What should I play?", end=False, reprompt="Name a song or artist.")
        ids, _ = search_queue(q)
        if not ids:
            return resp(f"I couldn't find {q}.")
        return play_at(0, ids)

    if intent in ("AMAZON.PauseIntent", "AMAZON.StopIntent", "AMAZON.CancelIntent") \
            or cmd == "PauseCommandIssued":
        return resp(directives=[STOP])

    if intent == "AMAZON.ResumeIntent" or cmd == "PlayCommandIssued":
        if cur_ids:
            return play_at(cur_idx, cur_ids, offset, speak=False)
        return resp("Nothing to resume. Ask me to play something." if speak else None)

    if intent == "AMAZON.NextIntent" or cmd == "NextCommandIssued":
        if cur_ids and cur_idx + 1 < len(cur_ids):
            return play_at(cur_idx + 1, cur_ids, speak=False)
        return resp("That's the end of the queue." if speak else None)

    if intent == "AMAZON.PreviousIntent" or cmd == "PreviousCommandIssued":
        if cur_ids:
            return play_at(max(cur_idx - 1, 0), cur_ids, speak=False)
        return resp()

    if intent == "AMAZON.StartOverIntent":
        if cur_ids:
            return play_at(cur_idx, cur_ids, speak=False)
        return resp()

    if intent == "AMAZON.HelpIntent":
        return resp("Say, play, and a song or artist. For example, play Arijit Singh.",
                    end=False, reprompt="What should I play?")

    if intent == "AMAZON.FallbackIntent":
        return resp("Say, play, and a song name.", end=False, reprompt="What should I play?")

    if intent:  # loop/shuffle/repeat etc.
        return resp("Sorry, that's not supported.")

    if rtype == "AudioPlayer.PlaybackNearlyFinished":
        idx, ids = parse_token(req.get("token", ""))
        if ids and idx + 1 < len(ids):
            for i in range(idx + 1, min(idx + 5, len(ids))):
                try:
                    d, _ = play_directive(i, ids, "ENQUEUE", prev_token=req["token"])
                    return resp(directives=[d])
                except Exception as ex:
                    print("enqueue failed", ids[i], ex, file=sys.stderr)
        return resp()

    if rtype == "AudioPlayer.PlaybackFailed":
        idx, ids = parse_token(req.get("token", ""))
        print("playback failed:", req.get("error"), file=sys.stderr)
        if ids and idx + 1 < len(ids):
            return play_at(idx + 1, ids, speak=False)
        return resp()

    # PlaybackStarted/Finished/Stopped, SessionEnded, System.ExceptionEncountered
    if rtype == "System.ExceptionEncountered":
        print("alexa error:", req.get("error"), file=sys.stderr)
    return {"version": "1.0", "response": {}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/stream/"):
            return self._stream(self.path[8:].split(".")[0].split("?")[0])
        self._send(200, {"ok": True})

    def _stream(self, vid):
        try:
            url, _, headers = resolve(vid)
            h = dict(headers)
            if self.headers.get("Range"):
                h["Range"] = self.headers["Range"]
            up = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=20)
        except Exception as ex:
            _cache.pop(vid, None)
            print("stream error:", vid, ex, file=sys.stderr)
            return self._send(502, {"error": "stream failed"})
        self.send_response(up.status)
        self.send_header("Content-Type", "audio/mp4")
        for k in ("Content-Length", "Content-Range", "Accept-Ranges"):
            if up.headers.get(k):
                self.send_header(k, up.headers[k])
        self.end_headers()
        try:
            while chunk := up.read(64 * 1024):
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            up.close()

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            app = (body.get("context", {}).get("System", {}).get("application", {})
                   .get("applicationId"))
            if SKILL_ID and app != SKILL_ID:
                return self._send(403, {"error": "wrong skill"})
            print("<-", body.get("request", {}).get("type"),
                  body.get("request", {}).get("intent", {}).get("name", ""))
            out = handle(body)
            rt = body.get("request", {}).get("type", "")
            if rt.startswith(("AudioPlayer.", "PlaybackController.")):
                out.get("response", {}).pop("shouldEndSession", None)
        except Exception as ex:
            print("error:", ex, file=sys.stderr)
            out = resp("Sorry, something went wrong.")
        self._send(200, out)

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print(f"Tube Player listening on :{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
