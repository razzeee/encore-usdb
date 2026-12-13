"""Song source for the account-based UltraStar Database at usdb.animux.de."""

import os
import re
import signal
import subprocess
import sys
import threading
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, build_opener, urlopen

from rpc import SourceError, request, serve

BASE = "https://usdb.animux.de/"
ORIGIN = urlsplit(BASE).netloc
MEDIA_HEADERS = {
    "AUDIO",
    "MP3",
    "VIDEO",
    "COVER",
    "BACKGROUND",
    "VOCALS",
    "INSTRUMENTAL",
    "PREVIEW",
}


class SongRows(HTMLParser):
    """Read the song rows from USDB's detailed list view."""

    def __init__(self, html):
        super().__init__()
        self.rows = []
        self.row = None
        self.in_cell = False
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "tr" and (song_id := attrs.get("data-songid", "")).isdigit():
            self.row = {
                "id": song_id,
                "cells": [],
                "cover": "",
                "preview": "",
                "stars": 0,
            }
        elif tag == "td" and self.row is not None:
            self.row["cells"].append([])
            self.in_cell = True
        elif self.row is not None and self.in_cell:
            column = len(self.row["cells"])
            src = attrs.get("src") or ""
            if tag == "source" and column == 1:
                self.row["preview"] = src
            elif tag == "img" and column == 2:
                self.row["cover"] = src
            elif tag == "img" and column == 11:
                self.row["stars"] += {"star.png": 1, "half_star.png": 0.5}.get(
                    src.rsplit("/", 1)[-1], 0
                )

    def handle_data(self, data):
        if self.row is not None and self.in_cell:
            self.row["cells"][-1].append(data)

    def handle_endtag(self, tag):
        if tag == "td":
            self.in_cell = False
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
            self.in_cell = False


def song_from_row(row):
    cells = ["".join(cell).strip() for cell in row["cells"]]
    if len(cells) < 12 or not cells[2] or not cells[3]:
        raise SourceError("USDB changed its song list format.")
    song = {"id": row["id"], "artist": cells[2], "title": cells[3]}
    for key, index in (("genre", 4), ("edition", 6), ("creator", 9)):
        if cells[index]:
            song[key] = cells[index]
    if cells[5].isdigit():
        song["year"] = int(cells[5])
    if cells[7].casefold() in {"yes", "ja", "no", "nein"}:
        song["goldenNotes"] = cells[7].casefold() in {"yes", "ja"}
    if cells[11].isascii() and cells[11].isdigit():
        song["views"] = int(cells[11])
    rating = cells[10].replace(",", ".")
    stars = float(rating) if re.fullmatch(r"[0-5](?:\.\d+)?", rating) else row["stars"]
    if 0 < stars <= 5:
        song["rating"] = stars / 5
    preview = urlsplit(urljoin(BASE, row["preview"]))
    if (
        row["preview"]
        and preview.scheme == "https"
        and preview.netloc
        in {ORIGIN, "audio-ssl.itunes.apple.com", "audio.itunes.apple.com"}
    ):
        song["preview"] = preview.geturl()
    if cells[8]:
        song["languages"] = [
            language.strip() for language in cells[8].split(",") if language.strip()
        ]
    if row["cover"]:
        cover = urljoin(BASE, row["cover"])
        url = urlsplit(cover)
        if (
            url.scheme == "https"
            and url.netloc == ORIGIN
            and url.path.startswith("/data/cover/")
        ):
            song["cover"] = cover
    return song


def artwork_url(value):
    value = unquote(value.strip())
    if re.fullmatch(r"[\w.-]+\.(?:jpg|jpeg|png)", value, re.I):
        return "https://assets.fanart.tv/fanart/" + value
    try:
        url = urlsplit(value if "://" in value else "https://" + value)
    except ValueError:
        return None
    if url.scheme == "https" and (
        re.fullmatch(r"is\d+-ssl\.mzstatic\.com", url.netloc)
        or url.netloc
        in {
            ORIGIN,
            "assets.fanart.tv",
            "images.fanart.tv",
            "i.ytimg.com",
            "i.scdn.co",
            "upload.wikimedia.org",
        }
    ):
        return url.geturl()
    return None


def download_artwork(chart, cover, destination, check_cancelled, progress):
    tags = {}
    for line in chart:
        key, _, value = line.partition(":")
        if key.upper() == "#VIDEO":
            for kind, link in re.findall(
                r"(?:^|,)\s*(co|bg)\s*=\s*([^,]+)", value, re.I
            ):
                tags[kind.lower()] = artwork_url(link)
        elif key.upper() in {"#COVER", "#BACKGROUND"} and "://" in value:
            tags.setdefault(
                "co" if key.upper() == "#COVER" else "bg", artwork_url(value)
            )
    for kind, links in (
        ("cover", [tags.get("co"), cover]),
        ("background", [tags.get("bg")]),
    ):
        for link in dict.fromkeys(links):
            if not link:
                continue
            progress(kind, f"Downloading {kind}", 0.95)
            try:
                with urlopen(request(link), timeout=6) as response:
                    data = response.read(8 * 1024 * 1024 + 1)
                check_cancelled()
                if len(data) > 8 * 1024 * 1024:
                    continue
                if data.startswith(b"\xff\xd8\xff"):
                    extension = "jpg"
                elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                    extension = "png"
                else:
                    continue
                name = f"{kind}.{extension}"
                (destination / name).write_bytes(data)
                yield f"#{kind.upper()}:{name}"
                break
            except (HTTPException, OSError):
                continue


def parse_chart(html):
    textarea = re.search(r"<textarea\b[^>]*>(.*?)</textarea\s*>", html, re.I | re.S)
    if not textarea:
        raise SourceError(
            "USDB did not return a chart. Check your account and try again."
        )
    chart = unescape(textarea[1]).lstrip("\ufeff \r\n\t")
    if not re.search(r"^#TITLE:", chart, re.M | re.I) or not re.search(
        r"^#BPM:", chart, re.M | re.I
    ):
        raise SourceError("USDB returned an invalid UltraStar chart.")
    return chart.splitlines()


def youtube_sources(chart):
    for line in chart:
        tag, _, value = line.partition(":")
        if tag.upper() != "#VIDEO":
            continue
        # USDB uses both direct video links and overloaded tags such as a=...,v=....
        value = value.strip()
        links = {
            key.lower(): youtube_url(unquote(link.strip()))
            for key, link in re.findall(r"(?:^|,)\s*([av])\s*=\s*([^,]*)", value, re.I)
        }
        video = links.get("v") if links else youtube_url(value)
        return links.get("a", video), video
    return None, None


def youtube_url(value):
    video_id = value
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        try:
            url = urlsplit(value)
        except ValueError:
            return None
        if url.scheme not in {"http", "https"}:
            return None
        if url.netloc.lower() == "youtu.be":
            video_id = url.path.removeprefix("/")
        elif url.netloc.lower() in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "www.youtube-nocookie.com",
        }:
            if url.path == "/watch":
                video_id = parse_qs(url.query).get("v", [""])[0]
            elif url.path.startswith(("/embed/", "/shorts/", "/v/", "/live/")):
                video_id = url.path.split("/", 2)[2].partition("&")[0]
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    return None


def stop_download(process):
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/pid", str(process.pid), "/t", "/f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def download_youtube(kind, url, destination, check_cancelled, progress, ffmpeg=None):
    conversion = []
    if kind == "audio":
        formats = "ba[acodec=opus]/ba[ext=m4a]/b[ext=mp4]"
        names = ("audio.flac",)
        conversion = ["--extract-audio", "--audio-format", "flac"]
        if ffmpeg:
            conversion.extend(["--ffmpeg-location", ffmpeg])
        overall = 0.25
    else:
        formats = "bv[ext=mp4][vcodec^=avc1][height<=720]/bv[ext=webm][height<=720]/b[ext=mp4][height<=720]"
        names = ("video.mp4", "video.webm")
        overall = 0.75
    # Keep partial downloads outside the song folder, including when Encore cancels and removes it.
    with TemporaryDirectory(prefix=f"usdb-{kind}-", dir=destination.parent) as temp:
        work = Path(temp)
        command = [
            os.environ.get("UV") or "uv",
            "tool",
            "run",
            "--python",
            "3.12",
            "--from",
            "yt-dlp[default,deno]==2026.12.6",
            "yt-dlp",
            "--ignore-config",
            "--no-playlist",
            "--fixup",
            "never",
            "--no-progress",
            "--socket-timeout",
            "10",
            "--retries",
            "1",
            "--fragment-retries",
            "1",
            "--max-filesize",
            "160M",
            "--format",
            formats,
            *conversion,
            "--output",
            str(work / f"{kind}.%(ext)s"),
            "--",
            url,
        ]
        deadline = monotonic() + 180
        process_options = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        log_path = work / "download.log"
        with log_path.open("wb") as error_log:
            with subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=error_log, **process_options
            ) as process:
                try:
                    while True:
                        progress(kind, f"Downloading YouTube {kind}", overall)
                        try:
                            status = process.wait(timeout=3)
                            break
                        except subprocess.TimeoutExpired:
                            if monotonic() >= deadline:
                                print(
                                    "USDB: YouTube download timed out.", file=sys.stderr
                                )
                                return None
                finally:
                    if process.poll() is None:
                        stop_download(process)
        check_cancelled()
        if status != 0:
            with log_path.open("rb") as error_log:
                error_log.seek(max(0, log_path.stat().st_size - 2048))
                print(
                    error_log.read().decode("utf-8", errors="replace"), file=sys.stderr
                )
            return None
        for name in names:
            candidate = work / name
            if candidate.is_file() and candidate.stat().st_size:
                candidate.replace(destination / name)
                return name
        return None


class SignInRejected(SourceError):
    pass


class Usdb:
    def __init__(self):
        self.tools = {}
        self.covers = {}
        self.lock = threading.Lock()
        self.session = None
        self.credentials = None
        self.download_video = True

    @staticmethod
    def page(session, link="", form=None, **query):
        url = BASE
        if link:
            url += "index.php?" + urlencode({"link": link, **query})
        data = urlencode(form).encode() if form is not None else None
        with session.open(request(url, data), timeout=6) as response:
            html = response.read().decode(
                response.headers.get_content_charset() or "utf-8", errors="replace"
            )
        # USDB sometimes serves a plain-text database error with HTTP 200.
        # Match the ASCII prefix even if the server mislabels the encoding.
        if html.lstrip("\ufeff \r\n\t").casefold().startswith("fehler - keine verbindung"):
            raise SourceError("USDB is temporarily unavailable. Try again later.")
        return html

    @classmethod
    def sign_in(cls, username, password):
        session = build_opener(HTTPCookieProcessor(CookieJar()))
        cls.page(session, form={"user": username, "pass": password, "login": "Login"})
        profile = cls.page(session, "profil")
        # A logged-in USDB header includes the account name in bold; guest headers do not.
        if not re.search(
            r"class=['\"]row3['\"]\s+colspan=['\"]2['\"]>\s*"
            r"<span class=['\"]gen['\"]>[^<]+ <b>[^<]+</b>",
            profile,
            re.I,
        ):
            if "You are not logged in" in profile or re.search(
                r"""<input\b[^>]*\bname\s*=\s*['"]?pass\b""", profile, re.I
            ):
                raise SignInRejected(
                    "USDB could not sign in. Check your username and password."
                )
            raise SourceError("Could not verify the USDB sign-in. Try again later.")
        return session

    def configure(self, options):
        username = (options.get("username") or "").strip()
        password = options.get("password") or ""
        with self.lock:
            self.download_video = options.get("download_video", True)
            self.session = None
            self.credentials = None
            if not username or not password:
                return {
                    "ready": False,
                    "action": "options",
                    "message": "Enter your USDB username and password in plugin settings.",
                }
            try:
                self.session = self.sign_in(username, password)
            except SignInRejected as error:
                return {"ready": False, "action": "options", "message": str(error)}
            except SourceError as error:
                return {"ready": False, "action": "retry", "message": str(error)}
            except (HTTPException, URLError, TimeoutError, OSError):
                return {
                    "ready": False,
                    "action": "retry",
                    "message": "Could not connect to USDB. Try again later.",
                }
            self.credentials = (username, password)
            return {"ready": True}

    def authenticated_page(self, link, form, **query):
        with self.lock:
            session = self.session
        if session is None:
            raise SourceError("Sign in to USDB in plugin settings.")
        html = self.page(session, link, form, **query)
        if "You are not logged in" not in html:
            return html
        with self.lock:
            if self.session is session:
                self.session = self.sign_in(*self.credentials)
            session = self.session
        if session is None:
            raise SourceError("Sign in to USDB in plugin settings.")
        return self.page(session, link, form, **query)

    def search(self, params, check_cancelled):
        query = (params.get("query") or "").strip()
        if query.casefold() == "usdb":
            query = ""
        artist, separator, title = query.partition(" - ")
        start = max(0, int(params.get("cursor") or 0))
        limit = max(1, min(int(params["limit"]), 100))
        order = {"views": "views", "rating": "rating"}.get(params.get("sort"), "id")
        if separator and artist and title:
            filters = [({"interpret": artist, "title": title}, start, limit)]
        elif query and limit > 1:
            filters = [
                ({"title": query}, (start + 1) // 2, (limit + 1) // 2),
                ({"interpret": query}, start // 2, limit // 2),
            ]
        else:
            filters = [({"title": query} if query else {}, start, limit)]
        results = {}
        more = False
        for fields, offset, count in filters:
            check_cancelled()
            decade = params.get("decade")
            for name in ("language", "genre"):
                if params.get(name):
                    fields[name] = params[name]
            if decade is not None:
                # USDB's year field matches a substring: 202 finds 2020–2029.
                fields["year"] = str(decade // 10)
            html = self.authenticated_page(
                "list",
                {
                    "order": order,
                    "ud": "desc",
                    "start": str(offset),
                    "limit": str(count),
                    "details": "1",
                    **fields,
                },
            )
            rows = SongRows(html).rows
            more = more or len(rows) == count
            for row in rows:
                results[row["id"]] = song_from_row(row)
        with self.lock:
            self.covers.update(
                {key: song["cover"] for key, song in results.items() if "cover" in song}
            )
        page = {"results": list(results.values())}
        if more:
            page["nextCursor"] = str(start + limit)
        return page

    def download(self, params, check_cancelled, progress):
        song_id = params["resultId"]
        if not song_id.isascii() or not song_id.isdecimal():
            raise SourceError("Invalid USDB song ID.")
        destination = Path(params["stagingDir"])
        progress("chart", "Downloading USDB chart", 0)
        html = self.authenticated_page("gettxt", {"wd": "1"}, id=song_id)
        chart = parse_chart(html)
        audio_url, video_url = youtube_sources(chart)
        if not audio_url:
            raise SourceError("This USDB chart has no supported YouTube audio link.")
        check_cancelled()
        audio_name = download_youtube(
            "audio",
            audio_url,
            destination,
            check_cancelled,
            progress,
            self.tools.get("ffmpeg"),
        )
        if not audio_name:
            raise SourceError(
                "Could not download the linked YouTube audio. Check your connection or try another chart."
            )
        check_cancelled()
        video = None
        if self.download_video and video_url:
            try:
                video = download_youtube(
                    "video", video_url, destination, check_cancelled, progress
                )
            except OSError as error:
                print(
                    f"USDB: Could not download YouTube video: {error}", file=sys.stderr
                )
        check_cancelled()
        lines = [f"#MP3:{audio_name}"]
        if video:
            lines.append(f"#VIDEO:{video}")
        with self.lock:
            cover = self.covers.get(song_id)
        lines.extend(
            download_artwork(chart, cover, destination, check_cancelled, progress)
        )
        lines.extend(
            line
            for line in chart
            if not (
                line.startswith("#")
                and line.partition(":")[0][1:].upper() in MEDIA_HEADERS
            )
        )
        notes = "song.txt"
        (destination / notes).write_text("\n".join([*lines, ""]), encoding="utf-8")
        progress("package", "Preparing song", 1)
        return {"notes": notes}


if __name__ == "__main__":
    serve(Usdb())
