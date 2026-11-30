"""フィードの解析（RSS / Atom）と取得先URLの組み立て。標準ライブラリのみ。"""
from __future__ import annotations

import ipaddress
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urlparse

ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_NS = "{http://www.youtube.com/xml/schemas/2015}"

KINDS = {
    "youtube": "YouTube（チャンネルID）",
    "github_releases": "GitHub リリース（owner/repo）",
    "github_commits": "GitHub コミット（owner/repo）",
    "rss": "RSS / Atom（URL）",
}

_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
# GitHub の owner は英数字とハイフン、repo は英数字で始まる（"." や ".." を通さない）
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


@dataclass(frozen=True)
class FeedItem:
    id: str
    title: str
    link: str


def feed_url(kind: str, target: str) -> str | None:
    """種類と入力値から取得URLを作る。不正な入力は None。"""
    target = target.strip()
    if kind == "youtube":
        if not _CHANNEL_ID_RE.match(target):
            return None
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={target}"
    if kind in ("github_releases", "github_commits"):
        if not _REPO_RE.match(target):
            return None
        suffix = "releases.atom" if kind == "github_releases" else "commits.atom"
        return f"https://github.com/{target}/{suffix}"
    if kind == "rss":
        return target if is_safe_url(target) else None
    return None


def is_safe_url(url: str) -> bool:
    """http(s) のみ、かつ localhost・プライベートIPを直接指定したものは拒否する。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # ホスト名は許可（DNS先の検査は取得時に行わない）
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)


def parse_feed(xml_text: str) -> tuple[str, list[FeedItem]]:
    """RSS / Atom を解析して (フィード名, 新しい順のアイテム) を返す。失敗時は ValueError。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"XML として読めません: {exc}") from exc

    if root.tag == "rss" or root.find("channel") is not None:
        channel = root.find("channel")
        if channel is None:
            raise ValueError("RSS の channel がありません")
        title = _text(channel.find("title"))
        items = []
        for item in channel.findall("item"):
            link = _text(item.find("link"))
            guid = _text(item.find("guid")) or link or _text(item.find("title"))
            items.append(FeedItem(id=guid, title=_text(item.find("title")), link=link))
        return title, items

    if root.tag == f"{ATOM_NS}feed" or root.tag == "feed":
        ns = ATOM_NS if root.tag.startswith("{") else ""
        title = _text(root.find(f"{ns}title"))
        items = []
        for entry in root.findall(f"{ns}entry"):
            link_el = entry.find(f"{ns}link")
            link = link_el.get("href", "") if link_el is not None else ""
            entry_id = _text(entry.find(f"{ns}id")) or link or _text(entry.find(f"{ns}title"))
            items.append(FeedItem(id=entry_id, title=_text(entry.find(f"{ns}title")), link=link))
        return title, items

    raise ValueError("RSS / Atom ではない形式です")


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""
