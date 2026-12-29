#!/usr/bin/env python3
"""
IPTV Playlist & EPG Auto-Validator for Xiaomi TV Stick HD (1 GB RAM) + OTT-Play FOSS.

Pipeline:
1. Fetches multiple curated open-source M3U playlists (Moldova + Russia).
2. Filters & classifies channels into 4 clean groups:
   - Молдова
   - Новости и Федеральные
   - Кино и Сериалы
   - Кинозалы
3. Runs a real 3-stage async media validation:
   a) Manifest fetch + header propagation (#EXTVLCOPT UA/Referer)
   b) HLS master -> <=1080p variant selection (drops 4K-only streams)
   c) First media segment download (160 KB) + MPEG-TS/fMP4 byte verification + speed/TTFB check
4. Deduplicates by canonical channel name, ranking by speed/latency/resolution,
   keeping 1 backup mirror from a different host for core channels.
5. Downloads full EPG XMLTV, matches channels by tvg-id or normalized name,
   trims programmes to [-6h, +48h] ONLY for live channels (~200 KB gzip),
   and emits playlist.m3u8 + epg.xml.gz + stats.json + index.html.
"""

from __future__ import annotations

import asyncio
import gzip
import html
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp

from config import (
    BACKUP_ELIGIBLE_KEYS,
    BLACKLIST_NAME_PATTERNS,
    CINEMA_ROOM_GROUP_KEYWORDS,
    CONCURRENCY,
    DEFAULT_USER_AGENT,
    EPG_HOURS_FUTURE,
    EPG_HOURS_PAST,
    EPG_SOURCES,
    GROUP_CINEMA_ROOMS,
    GROUP_MOLDOVA,
    GROUP_MOVIES,
    GROUP_NEWS_FEDERAL,
    GROUP_ORDER,
    MAX_PER_GROUP,
    MAX_TTFB_SEC,
    MAX_VIDEO_HEIGHT,
    MIN_SPEED_KBPS,
    MOVIE_NAME_KEYWORDS,
    MOVIES_GROUP_KEYWORDS,
    NEWS_GROUP_KEYWORDS,
    NEWS_NAME_KEYWORDS,
    PRIORITY_MOLDOVA,
    PRIORITY_MOVIES,
    PRIORITY_NEWS_FEDERAL,
    REQUEST_TIMEOUT_SEC,
    SEGMENT_PROBE_BYTES,
    SEGMENT_TIMEOUT_SEC,
    SOURCES,
    PlaylistSource,
)

BLACKLIST_RES = [re.compile(p, re.IGNORECASE) for p in BLACKLIST_NAME_PATTERNS]
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
EXTINF_TITLE_RE = re.compile(r'^#EXTINF:[^,"]*(?:"[^"]*"[^,"]*)*,(.*)$')
RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
NAME_TAG_RE = re.compile(r"[\(\[\{].*?[\)\]\}]")
MULTI_SPACE_RE = re.compile(r"\s+")
NON_ALNUM_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)

# Channel name cleanup aliases for canonical deduplication
CANONICAL_ALIASES: dict[str, str] = {
    "первыйканал": "первый",
    "1канал": "первый",
    "одинканал": "первый",
    "твцентр": "твц",
    "5канал": "пятыйканал",
    "пятый": "пятыйканал",
    "россиякультура": "россияк",
    "культура": "россияк",
    "тв3": "тв3",
    "рен": "рентв",
    "нтвмир": "нтвмир",
    "tvr1moldova": "tvrmoldova",
    "protvchişinău": "protvchisinau",
    "protvchisinau": "protvchisinau",
    "moldova1tv": "moldova1",
}


@dataclass
class ChannelEntry:
    name: str
    url: str
    source_name: str
    source_priority: int
    group: str
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    user_agent: str = ""
    referer: str = ""
    canonical_key: str = ""
    # Validation metrics
    alive: bool = False
    ttfb_ms: int = 99999
    speed_kbps: float = 0.0
    height: int = 0
    is_hls: bool = False
    error: str = ""
    extra_vlc_opts: list[str] = field(default_factory=list)

    @property
    def host(self) -> str:
        try:
            return (urlparse(self.url).hostname or "").lower()
        except Exception:
            return ""

    @property
    def quality_score(self) -> float:
        """Higher is better: balances latency, throughput, resolution <=1080p, and source priority."""
        res_bonus = 0.0
        if 720 <= self.height <= 1080:
            res_bonus = 30.0
        elif 480 <= self.height < 720:
            res_bonus = 15.0
        speed_score = min(self.speed_kbps / 50.0, 40.0)
        latency_penalty = min(self.ttfb_ms / 100.0, 45.0)
        priority_bonus = max(0, 10 - self.source_priority) * 1.5
        return res_bonus + speed_score + priority_bonus - latency_penalty


def clean_display_name(raw_name: str) -> str:
    """Removes noisy resolution/geo/source suffixes while keeping readable channel name."""
    name = raw_name.strip()
    # Strip trailing [Geo-blocked], (1080p), [Not 24/7], (2), etc.
    name = re.sub(r"\s*[\(\[]\s*(?:\d{3,4}[pi]|geo-blocked|not 24/7|hd|sd|fhd|hevc|\d+)\s*[\)\]]", "", name, flags=re.I)
    name = re.sub(r"\s{2,}", " ", name).strip(" -|•")
    return name or raw_name.strip()


def normalize_key(name: str) -> str:
    """Canonical lowercase key for channel deduplication and EPG matching."""
    s = clean_display_name(name).lower()
    s = s.replace("ё", "е")
    # Remove quality suffixes
    s = re.sub(r"\b(hd|fhd|fullhd|uhd|4k|sd|hevc|tv|тв|канал|channel|ru|md|оригинал|orig)\b", "", s)
    s = NAME_TAG_RE.sub("", s)
    s = NON_ALNUM_RE.sub("", s)
    if not s:
        s = NON_ALNUM_RE.sub("", name.lower().replace("ё", "е"))
    return CANONICAL_ALIASES.get(s, s)


def is_blacklisted(name: str, src_group: str) -> bool:
    combined = f"{name} {src_group}"
    if any(r.search(combined) for r in BLACKLIST_RES):
        return True
    # Reject explicit 4K/UHD-only named channels on 1080p stick
    if re.search(r"\b(4k|uhd|2160p)\b", name, re.IGNORECASE):
        return True
    return False


def classify_channel(
    name: str,
    src_group: str,
    source: PlaylistSource,
) -> Optional[str]:
    """Maps a channel into one of our 4 target groups or returns None to drop it."""
    if source.only_groups is not None:
        if src_group.strip() not in source.only_groups:
            return None

    if is_blacklisted(name, src_group):
        return None

    if source.default_region == "MD":
        return GROUP_MOLDOVA

    name_l = clean_display_name(name).lower()
    grp_l = src_group.lower()

    # Drop Russian regional/oblast clutter (e.g. "Первый Псковский | Псковская область")
    if "регионал" in grp_l or " | " in name:
        return None

    # Drop music channels that happen to contain "первый" (e.g. "Первый музыкальный")
    if "музыкал" in grp_l or "музыкальн" in name_l:
        return None

    # Check cinema rooms first (e.g. "Кинозалы Rutube/Antenna/Kinowalk")
    if any(k in grp_l for k in CINEMA_ROOM_GROUP_KEYWORDS):
        # Keep curated classic movie channels in GROUP_MOVIES even if tagged as кинозал
        if any(p in name_l for p in PRIORITY_MOVIES[:35]):
            return GROUP_MOVIES
        return GROUP_CINEMA_ROOMS

    # Check Movies & Series BEFORE federal so "НТВ Сериал / НТВ Хит / НТВ Первый Отдел" go to Movies
    if any(k in grp_l for k in MOVIES_GROUP_KEYWORDS) or any(k in name_l for k in MOVIE_NAME_KEYWORDS):
        return GROUP_MOVIES

    # Check News & Federal by explicit channel name
    if any(k in name_l for k in PRIORITY_NEWS_FEDERAL):
        return GROUP_NEWS_FEDERAL

    # Check News & Federal by group or broader name keywords
    if any(k in grp_l for k in NEWS_GROUP_KEYWORDS) or any(k in name_l for k in NEWS_NAME_KEYWORDS):
        return GROUP_NEWS_FEDERAL

    return None


def parse_m3u(text: str, source: PlaylistSource) -> list[ChannelEntry]:
    """Parses M3U/M3U8 text preserving tvg attributes and #EXTVLCOPT headers."""
    entries: list[ChannelEntry] = []
    lines = text.splitlines()
    extinf_attrs: dict[str, str] = {}
    extinf_name: Optional[str] = None
    vlc_ua = ""
    vlc_ref = ""
    vlc_opts: list[str] = []

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            extinf_attrs = {k.lower(): v for k, v in ATTR_RE.findall(line)}
            m_title = EXTINF_TITLE_RE.match(line)
            if m_title:
                extinf_name = m_title.group(1).strip()
            else:
                comma_idx = line.rfind(",")
                extinf_name = line[comma_idx + 1 :].strip() if comma_idx != -1 else ""
            vlc_ua = ""
            vlc_ref = ""
            vlc_opts = []
        elif line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:") :].strip()
            low = opt.lower()
            if low.startswith("http-user-agent="):
                vlc_ua = opt.split("=", 1)[1].strip()
            elif low.startswith("http-referrer=") or low.startswith("http-referer="):
                vlc_ref = opt.split("=", 1)[1].strip()
            else:
                vlc_opts.append(opt)
        elif line.startswith("#KODIPROP:"):
            continue
        elif line.startswith("#"):
            continue
        elif extinf_name is not None:
            url = line
            if url.startswith(("http://", "https://")):
                src_group = extinf_attrs.get("group-title", "")
                target_group = classify_channel(extinf_name, src_group, source)
                if target_group:
                    clean_name = clean_display_name(extinf_name)
                    # Handle inline pipe headers (url|User-Agent=...&Referer=...)
                    if "|" in url:
                        base_url, header_part = url.split("|", 1)
                        url = base_url.strip()
                        for kv in header_part.split("&"):
                            if "=" in kv:
                                hk, hv = kv.split("=", 1)
                                if hk.lower() == "user-agent" and not vlc_ua:
                                    vlc_ua = hv.strip()
                                elif hk.lower() in ("referer", "referrer") and not vlc_ref:
                                    vlc_ref = hv.strip()
                    entries.append(
                        ChannelEntry(
                            name=clean_name,
                            url=url,
                            source_name=source.name,
                            source_priority=source.priority,
                            group=target_group,
                            tvg_id=extinf_attrs.get("tvg-id", "").strip(),
                            tvg_name=extinf_attrs.get("tvg-name", "").strip(),
                            tvg_logo=extinf_attrs.get("tvg-logo", "").strip(),
                            user_agent=vlc_ua,
                            referer=vlc_ref,
                            canonical_key=normalize_key(clean_name),
                            extra_vlc_opts=vlc_opts,
                        )
                    )
            extinf_name = None
            extinf_attrs = {}
            vlc_ua = ""
            vlc_ref = ""
            vlc_opts = []

    return entries


def build_headers(ch: ChannelEntry) -> dict[str, str]:
    headers = {
        "User-Agent": ch.user_agent or DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Connection": "keep-alive",
    }
    if ch.referer:
        headers["Referer"] = ch.referer
    return headers


def looks_like_media_bytes(chunk: bytes, content_type: str) -> bool:
    """Checks that downloaded segment bytes are real media, not HTML/JSON/text error pages."""
    if len(chunk) < 512:
        return False
    ct = content_type.lower()
    if any(bad in ct for bad in ("text/html", "application/json", "text/plain", "image/")):
        return False
    head = chunk[:64].lstrip()
    if head.startswith((b"<!DOCTYPE", b"<html", b"<HTML", b"<?xml", b"{")):
        return False
    # MPEG-TS sync byte 0x47 every 188 bytes
    if chunk[0] == 0x47 and len(chunk) >= 377 and chunk[188] == 0x47:
        return True
    # ISO-BMFF / fMP4 / MP4 box signatures
    if len(chunk) >= 12 and chunk[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx"):
        return True
    # Matroska/WebM, FLV, ID3/AAC/ADTS, Ogg
    if chunk[:4] in (b"\x1a\x45\xdf\xa3", b"FLV\x01", b"OggS") or chunk[:3] == b"ID3":
        return True
    if chunk[0] == 0xFF and (chunk[1] & 0xF0) == 0xF0:  # ADTS AAC
        return True
    # Fallback: trusted binary video/stream content type with non-ASCII payload
    if any(ok in ct for ok in ("video/", "audio/", "mpegurl", "octet-stream", "mp2t")):
        return True
    return False


def pick_best_hls_variant(master_text: str, base_url: str) -> tuple[Optional[str], int]:
    """Selects highest quality variant <= MAX_VIDEO_HEIGHT (1080p) from HLS master playlist."""
    variants: list[tuple[int, int, str]] = []  # (height, bandwidth, url)
    lines = [l.strip() for l in master_text.splitlines() if l.strip()]
    for idx, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            height = 0
            bw = 0
            m_res = RESOLUTION_RE.search(line)
            if m_res:
                height = int(m_res.group(2))
            m_bw = BANDWIDTH_RE.search(line)
            if m_bw:
                bw = int(m_bw.group(1))
            # Find next non-comment URI line
            for nxt in lines[idx + 1 :]:
                if not nxt.startswith("#"):
                    variants.append((height, bw, urljoin(base_url, nxt)))
                    break

    if not variants:
        return None, 0

    # Prefer variants <= 1080p; if height unknown (0), allow it
    allowed = [v for v in variants if v[0] == 0 or v[0] <= MAX_VIDEO_HEIGHT]
    if not allowed:
        # All variants are >1080p (e.g., 4K-only stream) -> reject for 1080p stick
        return None, -1

    # Sort by height desc, then bandwidth desc (preferring crisp 1080p/720p)
    allowed.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best = allowed[0]
    return best[2], best[0]


def extract_media_segment_url(media_playlist: str, base_url: str) -> tuple[Optional[str], bool]:
    """
    Returns (segment_url, is_encrypted).
    Rejects VOD/static playlists with #EXT-X-ENDLIST unless they have live segments.
    """
    if "#EXT-X-ENDLIST" in media_playlist and "#EXT-X-PLAYLIST-TYPE:VOD" in media_playlist:
        return None, False

    encrypted = False
    segments: list[str] = []
    for raw in media_playlist.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line.upper():
            encrypted = True
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))

    if not segments:
        return None, encrypted
    # Pick the newest live segment (last or second-to-last)
    return segments[-1], encrypted


async def probe_stream(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    ch: ChannelEntry,
) -> ChannelEntry:
    """3-stage real stream probe: manifest -> <=1080p variant -> 160 KB segment speed/media check."""
    headers = build_headers(ch)
    async with sem:
        t0 = time.monotonic()
        try:
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SEC, sock_connect=3.5, sock_read=4.5)
            async with session.get(ch.url, headers=headers, timeout=timeout, allow_redirects=True) as resp:
                ttfb = time.monotonic() - t0
                if resp.status not in (200, 206):
                    ch.error = f"http_{resp.status}"
                    return ch
                if ttfb > MAX_TTFB_SEC:
                    ch.error = "slow_ttfb"
                    return ch

                final_url = str(resp.url)
                ct = (resp.headers.get("Content-Type") or "").lower()

                # Direct MPEG-TS / progressive stream (not HLS manifest)
                is_m3u8 = (
                    ".m3u8" in final_url.lower()
                    or "mpegurl" in ct
                    or "vnd.apple" in ct
                )
                if not is_m3u8:
                    # Bounded read: prevents infinite live MPEG-TS streams from hanging
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(32768):
                        buf.extend(chunk)
                        if len(buf) >= SEGMENT_PROBE_BYTES:
                            break
                    first_chunk = bytes(buf)
                    if first_chunk.lstrip().startswith(b"#EXTM3U"):
                        is_m3u8 = True
                        manifest_text = first_chunk.decode("utf-8", errors="ignore")
                    else:
                        elapsed = max(time.monotonic() - t0, 0.05)
                        speed_kbps = (len(first_chunk) / 1024.0) / elapsed
                        if looks_like_media_bytes(first_chunk, ct) and speed_kbps >= MIN_SPEED_KBPS:
                            ch.alive = True
                            ch.ttfb_ms = int(ttfb * 1000)
                            ch.speed_kbps = round(speed_kbps, 1)
                            return ch
                        ch.error = "bad_direct_stream"
                        return ch
                else:
                    raw_manifest = await resp.content.read(256 * 1024)
                    manifest_text = raw_manifest.decode("utf-8", errors="ignore")

            if "#EXTM3U" not in manifest_text:
                ch.error = "not_extm3u"
                return ch

            ch.is_hls = True
            media_text = manifest_text
            media_url = final_url

            # Stage 2: If master playlist, select <=1080p variant
            if "#EXT-X-STREAM-INF:" in manifest_text:
                variant_url, height = pick_best_hls_variant(manifest_text, final_url)
                if height == -1:
                    ch.error = "4k_only"
                    return ch
                if not variant_url:
                    ch.error = "no_variant"
                    return ch
                ch.height = height
                media_url = variant_url
                async with session.get(variant_url, headers=headers, timeout=timeout, allow_redirects=True) as vresp:
                    if vresp.status not in (200, 206):
                        ch.error = f"variant_http_{vresp.status}"
                        return ch
                    media_url = str(vresp.url)
                    media_text = (await vresp.content.read(256 * 1024)).decode("utf-8", errors="ignore")

            # Stage 3: Download real first segment and verify media bytes + speed
            seg_url, encrypted = extract_media_segment_url(media_text, media_url)
            if not seg_url:
                ch.error = "no_segments"
                return ch

            seg_t0 = time.monotonic()
            seg_timeout = aiohttp.ClientTimeout(total=SEGMENT_TIMEOUT_SEC, sock_connect=3.5, sock_read=5.0)
            async with session.get(seg_url, headers=headers, timeout=seg_timeout, allow_redirects=True) as sresp:
                if sresp.status not in (200, 206):
                    ch.error = f"seg_http_{sresp.status}"
                    return ch
                seg_ct = (sresp.headers.get("Content-Type") or "").lower()
                buf = bytearray()
                async for chunk in sresp.content.iter_chunked(32768):
                    buf.extend(chunk)
                    if len(buf) >= SEGMENT_PROBE_BYTES:
                        break
                seg_elapsed = max(time.monotonic() - seg_t0, 0.05)
                speed_kbps = (len(buf) / 1024.0) / seg_elapsed

                # Encrypted HLS (AES-128) won't have 0x47 sync byte before decryption,
                # so verify non-HTML binary payload & sufficient size/speed
                if encrypted:
                    valid_bytes = (
                        len(buf) >= 16384
                        and not buf[:32].lstrip().startswith((b"<!DOCTYPE", b"<html", b"<HTML", b"{"))
                        and "text/html" not in seg_ct
                    )
                else:
                    valid_bytes = looks_like_media_bytes(bytes(buf), seg_ct)

                if not valid_bytes:
                    ch.error = "invalid_media_bytes"
                    return ch
                if speed_kbps < MIN_SPEED_KBPS:
                    ch.error = f"slow_{int(speed_kbps)}kbps"
                    return ch

                ch.alive = True
                ch.ttfb_ms = int((time.monotonic() - t0) * 1000)
                ch.speed_kbps = round(speed_kbps, 1)
                return ch

        except asyncio.TimeoutError:
            ch.error = "timeout"
        except aiohttp.ClientError as exc:
            ch.error = f"client_{type(exc).__name__}"
        except Exception as exc:
            ch.error = f"err_{type(exc).__name__}"
        return ch


def channel_sort_rank(ch: ChannelEntry) -> tuple[int, int, float, str]:
    """Determines clean display ordering inside a group."""
    name_l = ch.name.lower()
    if ch.group == GROUP_MOLDOVA:
        prios = PRIORITY_MOLDOVA
    elif ch.group == GROUP_NEWS_FEDERAL:
        prios = PRIORITY_NEWS_FEDERAL
    else:
        prios = PRIORITY_MOVIES

    prio_idx = len(prios)
    for idx, kw in enumerate(prios):
        if kw in name_l:
            prio_idx = idx
            break
    is_backup = 1 if "[резерв]" in name_l else 0
    return (prio_idx, is_backup, -ch.quality_score, name_l)


def deduplicate_and_select(alive_channels: list[ChannelEntry]) -> list[ChannelEntry]:
    """Deduplicates by canonical channel key, selects fastest mirror + optional distinct-host backup."""
    by_group_key: dict[tuple[str, str], list[ChannelEntry]] = {}
    for ch in alive_channels:
        key = ch.canonical_key or ch.name.lower()
        by_group_key.setdefault((ch.group, key), []).append(ch)

    selected_by_group: dict[str, list[ChannelEntry]] = {g: [] for g in GROUP_ORDER}

    for (group, key), candidates in by_group_key.items():
        # Sort best quality first
        candidates.sort(key=lambda c: c.quality_score, reverse=True)
        primary = candidates[0]

        # Backfill missing logo or tvg-id from any sibling candidate
        if not primary.tvg_logo:
            for c in candidates[1:]:
                if c.tvg_logo:
                    primary.tvg_logo = c.tvg_logo
                    break
        if not primary.tvg_id:
            for c in candidates[1:]:
                if c.tvg_id:
                    primary.tvg_id = c.tvg_id
                    break

        selected_by_group[group].append(primary)

        # Keep 1 backup mirror on a distinct host for high-priority channels
        if key in BACKUP_ELIGIBLE_KEYS or group == GROUP_MOLDOVA:
            for c in candidates[1:]:
                if c.host and c.host != primary.host:
                    backup = ChannelEntry(
                        name=f"{primary.name} [Резерв]",
                        url=c.url,
                        source_name=c.source_name,
                        source_priority=c.source_priority,
                        group=group,
                        tvg_id=primary.tvg_id or c.tvg_id,
                        tvg_name=primary.tvg_name or c.tvg_name,
                        tvg_logo=primary.tvg_logo or c.tvg_logo,
                        user_agent=c.user_agent,
                        referer=c.referer,
                        canonical_key=key,
                        alive=True,
                        ttfb_ms=c.ttfb_ms,
                        speed_kbps=c.speed_kbps,
                        height=c.height,
                        is_hls=c.is_hls,
                        extra_vlc_opts=c.extra_vlc_opts,
                    )
                    selected_by_group[group].append(backup)
                    break

    final_list: list[ChannelEntry] = []
    for group in GROUP_ORDER:
        items = selected_by_group.get(group, [])
        items.sort(key=channel_sort_rank)
        cap = MAX_PER_GROUP.get(group, 60)
        final_list.extend(items[:cap])

    return final_list


def parse_xmltv_time(ts: str) -> Optional[datetime]:
    """Parses XMLTV timestamp like '20261229183000 +0300' into UTC datetime."""
    ts = ts.strip()
    if len(ts) < 14:
        return None
    base = ts[:14]
    tz_part = ts[14:].strip()
    try:
        dt = datetime.strptime(base, "%Y%m%d%H%M%S")
        if len(tz_part) == 5 and tz_part[0] in ("+", "-"):
            sign = 1 if tz_part[0] == "+" else -1
            oh = int(tz_part[1:3])
            om = int(tz_part[3:5])
            tz = timezone(timedelta(hours=sign * oh, minutes=sign * om))
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
        return dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def fetch_and_trim_epg(
    session: aiohttp.ClientSession,
    channels: list[ChannelEntry],
    out_epg_path: Path,
) -> dict[str, int]:
    """
    Streams full EPG XMLTV (.xml.gz), matches against our live channels by tvg-id OR normalized name,
    updates channel.tvg_id for exact OTT-Play FOSS EPG binding, and writes a tiny ~200 KB epg.xml.gz.
    """
    raw_gz: Optional[bytes] = None
    for url in EPG_SOURCES:
        try:
            timeout = aiohttp.ClientTimeout(total=45)
            async with session.get(url, headers={"User-Agent": DEFAULT_USER_AGENT}, timeout=timeout) as resp:
                if resp.status == 200:
                    raw_gz = await resp.read()
                    print(f"[EPG] Downloaded {len(raw_gz) / (1024 * 1024):.1f} MB from {url}")
                    break
        except Exception as exc:
            print(f"[EPG] Failed {url}: {exc}")

    if not raw_gz:
        return {"matched_channels": 0, "programmes": 0, "epg_kb": 0}

    # Build lookup sets from our selected channels
    wanted_ids: set[str] = {c.tvg_id.lower() for c in channels if c.tvg_id}
    wanted_keys: set[str] = {c.canonical_key for c in channels if c.canonical_key}

    now_utc = datetime.now(timezone.utc)
    win_start = now_utc - timedelta(hours=EPG_HOURS_PAST)
    win_end = now_utc + timedelta(hours=EPG_HOURS_FUTURE)

    matched_epg_ids: set[str] = set()
    matched_epg_ids_lower: dict[str, str] = {}
    key_to_epg_id: dict[str, str] = {}
    epg_id_to_icon: dict[str, str] = {}

    kept_channel_xml: list[bytes] = []
    kept_prog_xml: list[bytes] = []

    with gzip.GzipFile(fileobj=io.BytesIO(raw_gz), mode="rb") as gz:
        context = ET.iterparse(gz, events=("end",))
        for _, elem in context:
            tag = elem.tag
            if tag == "channel":
                cid = (elem.attrib.get("id") or "").strip()
                if cid:
                    cid_l = cid.lower()
                    matched = cid_l in wanted_ids
                    display_names = [
                        (dn.text or "").strip()
                        for dn in elem.findall("display-name")
                        if dn.text
                    ]
                    matched_keys: list[str] = []
                    for dn in display_names:
                        nk = normalize_key(dn)
                        if nk and nk in wanted_keys:
                            matched = True
                            matched_keys.append(nk)

                    if matched:
                        matched_epg_ids.add(cid)
                        matched_epg_ids_lower[cid_l] = cid
                        for nk in matched_keys:
                            key_to_epg_id.setdefault(nk, cid)
                        icon_el = elem.find("icon")
                        if icon_el is not None and icon_el.attrib.get("src"):
                            epg_id_to_icon.setdefault(cid, icon_el.attrib["src"].strip())
                        kept_channel_xml.append(ET.tostring(elem, encoding="utf-8"))
                elem.clear()

            elif tag == "programme":
                cid = (elem.attrib.get("channel") or "").strip()
                if cid in matched_epg_ids:
                    start_dt = parse_xmltv_time(elem.attrib.get("start", ""))
                    stop_dt = parse_xmltv_time(elem.attrib.get("stop", ""))
                    if start_dt and (stop_dt is None or stop_dt >= win_start) and start_dt <= win_end:
                        kept_prog_xml.append(ET.tostring(elem, encoding="utf-8"))
                elem.clear()

    # Bind matched EPG IDs (preserving exact XMLTV case) and fallback icons back onto our channels
    bound_count = 0
    for ch in channels:
        if ch.tvg_id and ch.tvg_id.lower() in matched_epg_ids_lower:
            ch.tvg_id = matched_epg_ids_lower[ch.tvg_id.lower()]
            bound_count += 1
        elif ch.canonical_key in key_to_epg_id:
            ch.tvg_id = key_to_epg_id[ch.canonical_key]
            bound_count += 1
        if not ch.tvg_logo and ch.tvg_id in epg_id_to_icon:
            ch.tvg_logo = epg_id_to_icon[ch.tvg_id]

    # Write compact gzipped XMLTV
    out_epg_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_epg_path, "wb", compresslevel=9) as out_gz:
        out_gz.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="iptv-md-ru-updater">\n')
        for ch_bytes in kept_channel_xml:
            out_gz.write(ch_bytes)
            out_gz.write(b"\n")
        for pr_bytes in kept_prog_xml:
            out_gz.write(pr_bytes)
            out_gz.write(b"\n")
        out_gz.write(b"</tv>\n")

    epg_kb = round(out_epg_path.stat().st_size / 1024.0, 1)
    print(
        f"[EPG] Trimmed to {len(matched_epg_ids)} EPG channels ({bound_count} bound), "
        f"{len(kept_prog_xml)} programmes -> {epg_kb} KB"
    )
    return {
        "matched_channels": bound_count,
        "programmes": len(kept_prog_xml),
        "epg_kb": int(epg_kb),
    }


def write_playlist_m3u8(
    channels: list[ChannelEntry],
    out_path: Path,
    epg_public_url: str,
) -> None:
    """Writes clean OTT-Play FOSS compatible M3U8 with embedded url-tvg and VLC headers."""
    header = '#EXTM3U'
    if epg_public_url:
        header += f' url-tvg="{epg_public_url}" x-tvg-url="{epg_public_url}"'
    lines = [header]

    for ch in channels:
        attrs = []
        if ch.tvg_id:
            attrs.append(f'tvg-id="{ch.tvg_id}"')
        if ch.tvg_logo:
            attrs.append(f'tvg-logo="{ch.tvg_logo}"')
        attrs.append(f'group-title="{ch.group}"')
        attr_str = " " + " ".join(attrs)
        lines.append(f"#EXTINF:-1{attr_str},{ch.name}")
        if ch.user_agent:
            lines.append(f"#EXTVLCOPT:http-user-agent={ch.user_agent}")
        if ch.referer:
            lines.append(f"#EXTVLCOPT:http-referrer={ch.referer}")
        for opt in ch.extra_vlc_opts:
            lines.append(f"#EXTVLCOPT:{opt}")
        lines.append(ch.url)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_status_page(
    dist_dir: Path,
    stats: dict,
    channels: list[ChannelEntry],
    base_public_url: str,
) -> None:
    """Writes stats.json and a lightweight index.html status dashboard for GitHub Pages."""
    (dist_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    playlist_url = f"{base_public_url.rstrip('/')}/playlist.m3u8" if base_public_url else "playlist.m3u8"
    epg_url = f"{base_public_url.rstrip('/')}/epg.xml.gz" if base_public_url else "epg.xml.gz"

    rows = []
    for g in GROUP_ORDER:
        cnt = stats["groups"].get(g, 0)
        rows.append(f"<tr><td>{html.escape(g)}</td><td><b>{cnt}</b></td></tr>")

    ch_preview = "\n".join(
        f"<li>[{html.escape(c.group)}] {html.escape(c.name)} "
        f"<small>({c.ttfb_ms} ms, {c.speed_kbps:.0f} KB/s)</small></li>"
        for c in channels[:60]
    )

    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IPTV MD+RU Auto-Updated Playlist</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 780px; margin: 24px auto; padding: 0 16px; background: #0f172a; color: #e2e8f0; }}
  code {{ background: #1e293b; padding: 4px 8px; border-radius: 6px; color: #38bdf8; word-break: break-all; }}
  table {{ border-collapse: collapse; width: 100%; margin: 16px 0; }}
  th, td {{ border: 1px solid #334155; padding: 8px 12px; text-align: left; }}
  th {{ background: #1e293b; }}
  small {{ color: #94a3b8; }}
</style>
</head>
<body>
  <h1>IPTV MD + RU (Auto-Validated)</h1>
  <p>Последнее обновление (UTC): <b>{html.escape(stats['updated_utc'])}</b></p>
  <p>Плейлист для OTT-Play FOSS:<br><code>{html.escape(playlist_url)}</code></p>
  <p>Облегчённый EPG ({stats['epg']['epg_kb']} КБ, вшит автоматически):<br><code>{html.escape(epg_url)}</code></p>
  <table>
    <tr><th>Категория</th><th>Живых каналов</th></tr>
    {''.join(rows)}
    <tr><th>Итого</th><th>{stats['selected_total']}</th></tr>
  </table>
  <p><small>Проверено кандидатов: {stats['probed_total']} | Живых до дедупликации: {stats['alive_total']} | EPG привязан к {stats['epg']['matched_channels']} каналам ({stats['epg']['programmes']} передач)</small></p>
  <h3>Первые 60 каналов</h3>
  <ol>{ch_preview}</ol>
</body>
</html>
"""
    (dist_dir / "index.html").write_text(page, encoding="utf-8")


async def run() -> int:
    dist_dir = Path(os.environ.get("OUT_DIR", "dist"))
    base_public_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    epg_public_url = f"{base_public_url}/epg.xml.gz" if base_public_url else ""

    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ssl=False, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        # Step 1: Fetch all upstream M3U sources concurrently
        async def fetch_source(src: PlaylistSource) -> list[ChannelEntry]:
            try:
                timeout = aiohttp.ClientTimeout(total=20)
                async with session.get(src.url, headers={"User-Agent": DEFAULT_USER_AGENT}, timeout=timeout) as resp:
                    if resp.status != 200:
                        print(f"[SRC] {src.name}: HTTP {resp.status}")
                        return []
                    text = await resp.text(encoding="utf-8", errors="ignore")
                    parsed = parse_m3u(text, src)
                    print(f"[SRC] {src.name}: kept {len(parsed)} candidate channels")
                    return parsed
            except Exception as exc:
                print(f"[SRC] {src.name}: ERR {exc}")
                return []

        results = await asyncio.gather(*(fetch_source(s) for s in SOURCES))

        # Deduplicate exact identical URLs before probing
        seen_urls: set[str] = set()
        candidates: list[ChannelEntry] = []
        for batch in results:
            for ch in batch:
                if ch.url not in seen_urls:
                    seen_urls.add(ch.url)
                    candidates.append(ch)

        print(f"[PROBE] Testing {len(candidates)} unique candidate streams (concurrency={CONCURRENCY})...")
        sem = asyncio.Semaphore(CONCURRENCY)
        probed = await asyncio.gather(*(probe_stream(session, sem, ch) for ch in candidates))
        alive = [ch for ch in probed if ch.alive]
        print(f"[PROBE] Alive & verified media: {len(alive)} / {len(candidates)}")

        if len(alive) < 10:
            print("[ERROR] Too few alive channels (<10); aborting publish to avoid overwriting good playlist!")
            return 1

        selected = deduplicate_and_select(alive)
        print(f"[SELECT] Final curated channels: {len(selected)}")

        # Step 2: Fetch & trim EPG strictly for selected channels
        epg_stats = await fetch_and_trim_epg(session, selected, dist_dir / "epg.xml.gz")

        # Step 3: Emit playlist.m3u8, stats.json, index.html
        write_playlist_m3u8(selected, dist_dir / "playlist.m3u8", epg_public_url)

        group_counts = {g: sum(1 for c in selected if c.group == g) for g in GROUP_ORDER}
        stats = {
            "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "probed_total": len(candidates),
            "alive_total": len(alive),
            "selected_total": len(selected),
            "groups": group_counts,
            "epg": epg_stats,
        }
        write_status_page(dist_dir, stats, selected, base_public_url)
        print(f"[DONE] Group counts: {group_counts}")
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
