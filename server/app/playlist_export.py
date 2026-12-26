"""In-memory portable playlist serialization for M3U8 and XSPF exports."""

from __future__ import annotations

import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

_CONTROL_CATEGORIES = frozenset(("Cc", "Zl", "Zp"))
_FILENAME_DROP_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp"))
_FILENAME_FORBIDDEN_CHARS = frozenset(('"', "/", "\\", ":"))
_NONCHARACTERS = frozenset(("\ufffe", "\uffff"))


def _sanitize_text(text: str) -> str:
    """Replace control and line/paragraph separators with spaces; drop U+FFFE/U+FFFF only."""
    chars: list[str] = []
    for ch in text:
        if ch in _NONCHARACTERS:
            continue
        if unicodedata.category(ch) in _CONTROL_CATEGORIES:
            chars.append(" ")
        else:
            chars.append(ch)
    return "".join(chars).strip()


def sanitize_m3u_text(text: str) -> str:
    """Sanitize metadata text for single-line M3U8 directives."""
    return _sanitize_text(text)


def sanitize_xspf_text(text: str) -> str:
    """Sanitize metadata text for XML 1.0 XSPF elements."""
    return _sanitize_text(text)


def content_disposition(name: str, ext: str) -> str:
    """Build an RFC 6266 / RFC 5987 Content-Disposition attachment header."""
    cleaned = "".join(
        ch
        for ch in name
        if unicodedata.category(ch) not in _FILENAME_DROP_CATEGORIES
        and ch not in _FILENAME_FORBIDDEN_CHARS
    ).strip()
    utf8_stem = cleaned or "playlist"
    ascii_stem = "".join(
        ch for ch in utf8_stem if 0x20 <= ord(ch) <= 0x7E and ch != ";"
    ).strip()
    if not ascii_stem:
        ascii_stem = "playlist"
    encoded = quote(f"{utf8_stem}.{ext}", safe="")
    return f'attachment; filename="{ascii_stem}.{ext}"; filename*=UTF-8\'\'{encoded}'


def format_m3u8(name: str, tracks: Sequence[Mapping[str, Any]]) -> bytes:
    """Serialize a playlist to UTF-8 M3U8 with portable track URIs."""
    lines = ["#EXTM3U", f"#PLAYLIST:{sanitize_m3u_text(name)}"]
    for track in tracks:
        duration_ms = int(track.get("duration_ms") or 0)
        seconds = round(duration_ms / 1000) if duration_ms > 0 else -1
        artist_s = sanitize_m3u_text(str(track.get("artist") or ""))
        title_s = sanitize_m3u_text(str(track.get("title") or ""))
        label = f"{artist_s} - {title_s}" if artist_s else title_s
        lines.append(f"#EXTINF:{seconds},{label}")
        lines.append(f"apertonodo:track:{track['track_id']}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def format_xspf(name: str, tracks: Sequence[Mapping[str, Any]]) -> bytes:
    """Serialize a playlist to UTF-8 XSPF (XML 1.0) without location elements."""
    root = ET.Element("playlist", {"version": "1", "xmlns": "http://xspf.org/ns/0/"})
    title_el = ET.SubElement(root, "title")
    title_el.text = sanitize_xspf_text(name)
    track_list = ET.SubElement(root, "trackList")
    for track in tracks:
        track_el = ET.SubElement(track_list, "track")
        t_el = ET.SubElement(track_el, "title")
        t_el.text = sanitize_xspf_text(str(track.get("title") or ""))
        artist_s = sanitize_xspf_text(str(track.get("artist") or ""))
        if artist_s:
            c_el = ET.SubElement(track_el, "creator")
            c_el.text = artist_s
        duration_ms = int(track.get("duration_ms") or 0)
        if duration_ms > 0:
            d_el = ET.SubElement(track_el, "duration")
            d_el.text = str(duration_ms)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
