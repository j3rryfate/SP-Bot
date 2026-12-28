"""Spotify metadata lookup (with no-Premium embed/Deezer fallback) + yt-dlp native M4A/AAC remux + mutagen MP4 tagging."""
from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import spotipy
import yt_dlp
from mutagen.mp4 import MP4, MP4Cover
from spotipy.oauth2 import SpotifyClientCredentials

logger = logging.getLogger(__name__)

SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|album|playlist)/([A-Za-z0-9]+))|"
    r"(?:spotify:(track|album|playlist):([A-Za-z0-9]+))"
)

NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


@dataclass
class TrackInfo:
    spotify_id: str
    title: str
    artist: str
    album: str
    release_date: str
    duration_sec: int
    cover_url: Optional[str]


@dataclass
class CollectionInfo:
    kind: str  # 'album' or 'playlist'
    title: str
    artist: str
    release_date: str
    total_tracks: int
    cover_url: Optional[str]
    tracks: List[TrackInfo]


def parse_spotify_url(text: str) -> Optional[Tuple[str, str]]:
    """Return ('track'|'album'|'playlist', spotify_id) if found."""
    m = SPOTIFY_URL_RE.search(text or "")
    if not m:
        return None
    kind = m.group(1) or m.group(3)
    item_id = m.group(2) or m.group(4)
    return kind, item_id


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" ._")
    return (cleaned or "track")[:max_len]


def cleanup_directory(path: Path) -> None:
    """Safely remove a temporary download directory."""
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except Exception as exc:
        logger.warning("Cleanup failed for %s: %s", path, exc)


def sweep_download_root(download_root: Path) -> int:
    """Remove any leftover temp folders from prior runs on startup."""
    removed = 0
    if not download_root.exists():
        download_root.mkdir(parents=True, exist_ok=True)
        return 0
    for child in download_root.iterdir():
        try:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        except Exception as exc:
            logger.warning("Startup sweep failed for %s: %s", child, exc)
    return removed


def _extract_embed_entity(kind: str, item_id: str) -> Dict[str, Any]:
    """Fetch public Spotify embed page (no auth, no Premium required) and return entity dict."""
    url = f"https://open.spotify.com/embed/{kind}/{item_id}"
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=15)
    resp.raise_for_status()
    m = NEXT_DATA_RE.search(resp.text)
    if not m:
        raise RuntimeError(f"Could not parse Spotify embed data for {kind}/{item_id}")
    data = json.loads(m.group(1))
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity")
    )
    if not isinstance(entity, dict):
        raise RuntimeError(f"Missing entity metadata in Spotify embed for {kind}/{item_id}")
    return entity


def _pick_best_cover(visual_identity: Optional[dict]) -> Optional[str]:
    if not isinstance(visual_identity, dict):
        return None
    images = visual_identity.get("image") or []
    if not images:
        return None
    # Sort descending by width/height if present
    sorted_imgs = sorted(
        (img for img in images if isinstance(img, dict) and img.get("url")),
        key=lambda x: int(x.get("maxWidth") or x.get("width") or 0),
        reverse=True,
    )
    return sorted_imgs[0]["url"] if sorted_imgs else None


class SpotifyMusicService:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        download_root: Path,
        cookies_file: Optional[Path] = None,
        max_file_mb: int = 48,
        max_playlist_tracks: int = 20,
    ) -> None:
        self.sp: Optional[spotipy.Spotify] = None
        if client_id and client_secret:
            auth = SpotifyClientCredentials(
                client_id=client_id,
                client_secret=client_secret,
            )
            self.sp = spotipy.Spotify(auth_manager=auth, requests_timeout=12, retries=0)
        self._api_disabled = self.sp is None
        self.download_root = download_root
        self.cookies_file = cookies_file
        self.max_file_mb = max_file_mb
        self.max_playlist_tracks = max_playlist_tracks

    @staticmethod
    def _track_from_raw(item: dict, album_override: Optional[dict] = None) -> TrackInfo:
        album = album_override or item.get("album") or {}
        images = album.get("images") or []
        cover_url = images[0]["url"] if images else None
        artists = ", ".join(a["name"] for a in item.get("artists", []) if a.get("name"))
        duration_sec = int(round((item.get("duration_ms") or 0) / 1000))
        return TrackInfo(
            spotify_id=item["id"],
            title=item.get("name", "Unknown Title"),
            artist=artists or "Unknown Artist",
            album=album.get("name", ""),
            release_date=album.get("release_date", ""),
            duration_sec=duration_sec,
            cover_url=cover_url,
        )

    def _maybe_disable_api(self, exc: Exception) -> None:
        msg = str(exc)
        if "403" in msg or "Active premium subscription required" in msg:
            if not self._api_disabled:
                logger.warning(
                    "Spotify Web API returned 403 (Premium required). "
                    "Switching automatically to no-auth embed/Deezer fallback."
                )
            self._api_disabled = True

    def _fetch_track_embed(self, track_id: str) -> TrackInfo:
        try:
            entity = _extract_embed_entity("track", track_id)
            title = entity.get("name") or entity.get("title") or "Unknown Title"
            artists_list = entity.get("artists") or []
            if isinstance(artists_list, list) and artists_list:
                artist = ", ".join(
                    a.get("name", "") for a in artists_list if isinstance(a, dict) and a.get("name")
                )
            else:
                artist = str(entity.get("subtitle") or "Unknown Artist")
            duration_ms = entity.get("duration") or entity.get("duration_ms") or 0
            duration_sec = int(round(int(duration_ms) / 1000)) if duration_ms else 0
            cover_url = _pick_best_cover(entity.get("visualIdentity"))
            release = ""
            rel_obj = entity.get("releaseDate")
            if isinstance(rel_obj, dict):
                release = str(rel_obj.get("isoString") or "")
            return TrackInfo(
                spotify_id=track_id,
                title=str(title),
                artist=artist or "Unknown Artist",
                album="",
                release_date=release,
                duration_sec=duration_sec,
                cover_url=cover_url,
            )
        except Exception as exc:
            logger.warning("Embed parse failed for track %s (%s); trying oEmbed.", track_id, exc)
            oembed_url = f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}"
            resp = requests.get(oembed_url, headers=HTTP_HEADERS, timeout=15)
            resp.raise_for_status()
            oe = resp.json()
            title = str(oe.get("title") or "Unknown Title")
            return TrackInfo(
                spotify_id=track_id,
                title=title,
                artist="Unknown Artist",
                album="",
                release_date="",
                duration_sec=0,
                cover_url=oe.get("thumbnail_url"),
            )

    def _fetch_collection_embed(self, kind: str, item_id: str) -> Tuple[str, List[TrackInfo]]:
        entity = _extract_embed_entity(kind, item_id)
        name = str(entity.get("name") or entity.get("title") or kind.title())
        cover_url = _pick_best_cover(entity.get("visualIdentity"))
        track_list = entity.get("trackList") or []
        tracks: List[TrackInfo] = []
        for entry in track_list[: self.max_playlist_tracks]:
            if not isinstance(entry, dict):
                continue
            uri = str(entry.get("uri") or "")
            tid = uri.split(":")[-1] if uri else ""
            if not tid:
                continue
            title = str(entry.get("title") or "Unknown Title")
            artist = str(entry.get("subtitle") or "Unknown Artist").replace("\xa0", " ")
            duration_ms = entry.get("duration") or 0
            duration_sec = int(round(int(duration_ms) / 1000)) if duration_ms else 0
            tracks.append(
                TrackInfo(
                    spotify_id=tid,
                    title=title,
                    artist=artist,
                    album=name if kind == "album" else "",
                    release_date="",
                    duration_sec=duration_sec,
                    cover_url=cover_url,
                )
            )
        return name, tracks

    @staticmethod
    def _search_deezer(query: str, limit: int = 5) -> List[TrackInfo]:
        """Public zero-auth music search fallback using Deezer API."""
        resp = requests.get(
            "https://api.deezer.com/search",
            params={"q": query, "limit": limit},
            headers=HTTP_HEADERS,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        tracks: List[TrackInfo] = []
        for item in data[:limit]:
            dz_id = item.get("id")
            if not dz_id:
                continue
            artist_obj = item.get("artist") or {}
            album_obj = item.get("album") or {}
            cover_url = (
                album_obj.get("cover_xl")
                or album_obj.get("cover_big")
                or album_obj.get("cover_medium")
            )
            tracks.append(
                TrackInfo(
                    spotify_id=f"dz_{dz_id}",
                    title=str(item.get("title") or "Unknown Title"),
                    artist=str(artist_obj.get("name") or "Unknown Artist"),
                    album=str(album_obj.get("title") or ""),
                    release_date="",
                    duration_sec=int(item.get("duration") or 0),
                    cover_url=cover_url,
                )
            )
        return tracks

    @staticmethod
    def _fetch_deezer_track(dz_id: str) -> TrackInfo:
        resp = requests.get(
            f"https://api.deezer.com/track/{dz_id}",
            headers=HTTP_HEADERS,
            timeout=15,
        )
        resp.raise_for_status()
        item = resp.json()
        artist_obj = item.get("artist") or {}
        album_obj = item.get("album") or {}
        cover_url = (
            album_obj.get("cover_xl")
            or album_obj.get("cover_big")
            or album_obj.get("cover_medium")
        )
        return TrackInfo(
            spotify_id=f"dz_{dz_id}",
            title=str(item.get("title") or "Unknown Title"),
            artist=str(artist_obj.get("name") or "Unknown Artist"),
            album=str(album_obj.get("title") or ""),
            release_date=str(item.get("release_date") or ""),
            duration_sec=int(item.get("duration") or 0),
            cover_url=cover_url,
        )

    def fetch_track(self, track_id: str) -> TrackInfo:
        if track_id.startswith("dz_"):
            return self._fetch_deezer_track(track_id[3:])
        if not self._api_disabled and self.sp is not None:
            try:
                raw = self.sp.track(track_id)
                return self._track_from_raw(raw)
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy fetch_track failed (%s); using embed fallback.", exc)
        return self._fetch_track_embed(track_id)

    @staticmethod
    def _clean_date(raw: str) -> str:
        raw = (raw or "").strip()
        if not raw:
            return "-"
        return raw.split("T", 1)[0]

    def _fetch_collection_embed_info(self, kind: str, item_id: str) -> CollectionInfo:
        entity = _extract_embed_entity(kind, item_id)
        name = str(entity.get("name") or entity.get("title") or kind.title())
        artists_list = entity.get("artists") or []
        if isinstance(artists_list, list) and artists_list:
            artist = ", ".join(
                a.get("name", "") for a in artists_list if isinstance(a, dict) and a.get("name")
            )
        else:
            artist = str(entity.get("subtitle") or "Various Artists").replace("\xa0", " ")
        rel_obj = entity.get("releaseDate")
        release_date = self._clean_date(str(rel_obj.get("isoString") or "")) if isinstance(rel_obj, dict) else "-"
        cover_url = _pick_best_cover(entity.get("visualIdentity"))
        track_list = entity.get("trackList") or []
        total_tracks = len(track_list)

        tracks: List[TrackInfo] = []
        for entry in track_list[: self.max_playlist_tracks]:
            if not isinstance(entry, dict):
                continue
            uri = str(entry.get("uri") or "")
            tid = uri.split(":")[-1] if uri else ""
            if not tid:
                continue
            t_title = str(entry.get("title") or "Unknown Title")
            t_artist = str(entry.get("subtitle") or artist or "Unknown Artist").replace("\xa0", " ")
            duration_ms = entry.get("duration") or 0
            duration_sec = int(round(int(duration_ms) / 1000)) if duration_ms else 0
            tracks.append(
                TrackInfo(
                    spotify_id=tid,
                    title=t_title,
                    artist=t_artist,
                    album=name if kind == "album" else "",
                    release_date=release_date if release_date != "-" else "",
                    duration_sec=duration_sec,
                    cover_url=cover_url,
                )
            )
        return CollectionInfo(
            kind=kind,
            title=name,
            artist=artist or "Various Artists",
            release_date=release_date,
            total_tracks=total_tracks,
            cover_url=cover_url,
            tracks=tracks,
        )

    def fetch_album(self, album_id: str) -> CollectionInfo:
        if not self._api_disabled and self.sp is not None:
            try:
                album = self.sp.album(album_id)
                album_name = album.get("name", "Album")
                artists = ", ".join(a["name"] for a in album.get("artists", []) if a.get("name"))
                release_date = self._clean_date(album.get("release_date", ""))
                images = album.get("images") or []
                cover_url = images[0]["url"] if images else None
                total_tracks = int(album.get("total_tracks") or len((album.get("tracks") or {}).get("items") or []))
                items = (album.get("tracks") or {}).get("items") or []
                tracks = [
                    self._track_from_raw(t, album_override=album)
                    for t in items[: self.max_playlist_tracks]
                    if t and t.get("id")
                ]
                return CollectionInfo(
                    kind="album",
                    title=album_name,
                    artist=artists or "Various Artists",
                    release_date=release_date,
                    total_tracks=total_tracks,
                    cover_url=cover_url,
                    tracks=tracks,
                )
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy fetch_album failed (%s); using embed fallback.", exc)
        return self._fetch_collection_embed_info("album", album_id)

    def fetch_playlist(self, playlist_id: str) -> CollectionInfo:
        if not self._api_disabled and self.sp is not None:
            try:
                pl = self.sp.playlist(playlist_id)
                pl_name = pl.get("name", "Playlist")
                owner = (pl.get("owner") or {}).get("display_name") or "Spotify"
                images = pl.get("images") or []
                cover_url = images[0]["url"] if images else None
                total_tracks = int((pl.get("tracks") or {}).get("total") or 0)
                items = (pl.get("tracks") or {}).get("items") or []
                tracks: List[TrackInfo] = []
                for entry in items:
                    t = entry.get("track") if isinstance(entry, dict) else None
                    if t and t.get("id") and t.get("type", "track") == "track":
                        tracks.append(self._track_from_raw(t))
                        if len(tracks) >= self.max_playlist_tracks:
                            break
                return CollectionInfo(
                    kind="playlist",
                    title=pl_name,
                    artist=owner,
                    release_date="-",
                    total_tracks=total_tracks or len(tracks),
                    cover_url=cover_url,
                    tracks=tracks,
                )
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy fetch_playlist failed (%s); using embed fallback.", exc)
        return self._fetch_collection_embed_info("playlist", playlist_id)

    def fetch_album_tracks(self, album_id: str) -> Tuple[str, List[TrackInfo]]:
        if not self._api_disabled and self.sp is not None:
            try:
                album = self.sp.album(album_id)
                album_name = album.get("name", "Album")
                items = (album.get("tracks") or {}).get("items") or []
                tracks = [
                    self._track_from_raw(t, album_override=album)
                    for t in items[: self.max_playlist_tracks]
                    if t and t.get("id")
                ]
                return album_name, tracks
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy fetch_album_tracks failed (%s); using embed fallback.", exc)
        return self._fetch_collection_embed("album", album_id)

    def fetch_playlist_tracks(self, playlist_id: str) -> Tuple[str, List[TrackInfo]]:
        if not self._api_disabled and self.sp is not None:
            try:
                pl = self.sp.playlist(playlist_id)
                pl_name = pl.get("name", "Playlist")
                items = (pl.get("tracks") or {}).get("items") or []
                tracks: List[TrackInfo] = []
                for entry in items:
                    t = entry.get("track") if isinstance(entry, dict) else None
                    if t and t.get("id") and t.get("type", "track") == "track":
                        tracks.append(self._track_from_raw(t))
                        if len(tracks) >= self.max_playlist_tracks:
                            break
                return pl_name, tracks
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy fetch_playlist_tracks failed (%s); using embed fallback.", exc)
        return self._fetch_collection_embed("playlist", playlist_id)

    def search_tracks(self, query: str, limit: int = 5) -> List[TrackInfo]:
        if not self._api_disabled and self.sp is not None:
            try:
                res = self.sp.search(q=query, type="track", limit=limit)
                items = (res.get("tracks") or {}).get("items") or []
                return [self._track_from_raw(t) for t in items if t and t.get("id")]
            except Exception as exc:
                self._maybe_disable_api(exc)
                logger.warning("Spotipy search_tracks failed (%s); using Deezer fallback.", exc)
        return self._search_deezer(query, limit=limit)

    def _download_cover(self, cover_url: Optional[str], work_dir: Path) -> Optional[Path]:
        if not cover_url:
            return None
        try:
            resp = requests.get(cover_url, headers=HTTP_HEADERS, timeout=15)
            resp.raise_for_status()
            cover_path = work_dir / "cover.jpg"
            cover_path.write_bytes(resp.content)
            return cover_path
        except Exception as exc:
            logger.warning("Failed to download cover %s: %s", cover_url, exc)
            return None

    @staticmethod
    def _tag_m4a(file_path: Path, track: TrackInfo, cover_path: Optional[Path]) -> None:
        audio = MP4(str(file_path))
        audio["\xa9nam"] = [track.title]
        audio["\xa9ART"] = [track.artist]
        if track.album:
            audio["\xa9alb"] = [track.album]
        if track.release_date:
            audio["\xa9day"] = [track.release_date[:4]]
        if cover_path and cover_path.exists():
            img_data = cover_path.read_bytes()
            img_fmt = MP4Cover.FORMAT_PNG if cover_path.suffix.lower() == ".png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(img_data, imageformat=img_fmt)]
        audio.save()

    def download_m4a(self, track: TrackInfo) -> Tuple[Path, Optional[Path], Path]:
        """
        Download native AAC/M4A from YouTube (no lossy MP3 re-encode),
        tag metadata & cover art with mutagen, and return:
          (m4a_path, cover_path, work_dir)
        Caller MUST call cleanup_directory(work_dir) in a finally block.
        """
        work_dir = self.download_root / f"{track.spotify_id}_{uuid.uuid4().hex[:8]}"
        work_dir.mkdir(parents=True, exist_ok=True)

        try:
            safe_name = sanitize_filename(f"{track.artist} - {track.title}")
            outtmpl = str(work_dir / f"{safe_name}.%(ext)s")
            query = (
                f"ytsearch1:{track.title} audio"
                if track.artist == "Unknown Artist"
                else f"ytsearch1:{track.artist} - {track.title} audio"
            )

            ydl_opts = {
                "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
                "outtmpl": outtmpl,
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "keepvideo": False,
                "max_filesize": self.max_file_mb * 1024 * 1024,
                "socket_timeout": 20,
                "retries": 2,
                "fragment_retries": 2,
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "m4a",
                        "preferredquality": "0",
                    }
                ],
                "cachedir": False,
            }

            if self.cookies_file and self.cookies_file.exists():
                ydl_opts["cookiefile"] = str(self.cookies_file)

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.extract_info(query, download=True)

            m4a_files = sorted(work_dir.glob("*.m4a"))
            if not m4a_files:
                raise RuntimeError("No M4A output file produced by yt-dlp.")

            m4a_path = m4a_files[0]
            size_mb = m4a_path.stat().st_size / (1024 * 1024)
            if size_mb > self.max_file_mb:
                raise RuntimeError(f"File too large ({size_mb:.1f} MB > {self.max_file_mb} MB limit).")

            cover_path = self._download_cover(track.cover_url, work_dir)
            try:
                self._tag_m4a(m4a_path, track, cover_path)
            except Exception as exc:
                logger.warning("Tagging failed for %s: %s", track.spotify_id, exc)

            return m4a_path, cover_path, work_dir
        except Exception:
            cleanup_directory(work_dir)
            raise