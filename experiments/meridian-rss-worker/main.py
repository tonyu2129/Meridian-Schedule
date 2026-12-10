"""驗證 Python Worker 擷取 Koyuki RSS、寫入 KV 與公開讀回。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from urllib.parse import urlsplit
from xml.etree import ElementTree

from workers import Response, WorkerEntrypoint, fetch

ACCOUNT = "Koyuki_TeRaz"
RSS_URL = f"https://nitter.gq/{ACCOUNT}/rss"
SNAPSHOT_KEY = "meridian-rss.json"
MAX_RSS_BYTES = 2 * 1024 * 1024
TAIPEI = timezone(timedelta(hours=8))
JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}


def json_response(value, *, status=200, headers=None):
    return Response(
        json.dumps(value, ensure_ascii=False),
        status=status,
        headers=JSON_HEADERS | (headers or {}),
    )


def verify_rss(xml):
    if len(xml.encode("utf-8")) > MAX_RSS_BYTES:
        raise ValueError("RSS 超過 2 MiB")

    root = ElementTree.fromstring(xml)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise ValueError("找不到 RSS channel")

    profile = urlsplit(channel.findtext("link", "").strip())
    if profile.scheme != "https" or profile.path.strip("/").casefold() != ACCOUNT.casefold():
        raise ValueError("RSS channel 帳號不符")

    items = channel.findall("item")
    for item in items:
        link = urlsplit(item.findtext("link", "").strip())
        prefix, _, post_id = link.path.rstrip("/").rpartition("/status/")
        if (link.scheme == "https" and link.hostname in {"nitter.gq", "x.com", "twitter.com"}
                and prefix.casefold() == f"/{ACCOUNT.casefold()}"
                and post_id.isascii() and post_id.isdecimal()
                and item.findtext("description", "").strip()):
            return len(items), post_id
    raise ValueError("找不到可核對的 Koyuki 貼文")


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if path == f"/{SNAPSHOT_KEY}":
            if request.method in {"GET", "HEAD"}:
                return await self.read_snapshot(request.method)
            return json_response({"error": "method_not_allowed"}, status=405, headers={"Allow": "GET, HEAD"})

        if path == "/refresh":
            if request.method == "POST":
                return await self.refresh(request)
            return json_response({"error": "method_not_allowed"}, status=405, headers={"Allow": "POST"})

        return json_response({"error": "not_found"}, status=404)

    async def read_snapshot(self, method):
        try:
            snapshot = await self.env.RSS_KV.get(SNAPSHOT_KEY)
        except Exception:
            return json_response({"error": "kv_read_failed"}, status=503)
        if snapshot is None:
            return json_response({"error": "snapshot_missing"}, status=404)
        return Response(None if method == "HEAD" else snapshot, headers=JSON_HEADERS)

    async def refresh(self, request):
        token = getattr(self.env, "REFRESH_TOKEN", None)
        if not token:
            return json_response({"error": "refresh_not_configured"}, status=503)

        authorization = request.headers.get("Authorization") or ""
        if not compare_digest(authorization.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
            return json_response({"error": "unauthorized"}, status=401)

        try:
            async with asyncio.timeout(15):
                upstream = await fetch(RSS_URL, headers={"Accept": "application/rss+xml, application/xml"})
                if upstream.status != 200:
                    return json_response(
                        {"error": "upstream_http_error", "upstream_status": upstream.status}, status=502,
                    )
                xml = await upstream.text()
        except Exception:
            return json_response({"error": "upstream_fetch_failed"}, status=502)

        try:
            items_total, post_id = verify_rss(xml)
        except (ElementTree.ParseError, ValueError):
            return json_response({"error": "invalid_rss"}, status=502)

        receipt = {
            "account": ACCOUNT,
            "source_url": RSS_URL,
            "collected_at": datetime.now(TAIPEI).isoformat(timespec="seconds"),
            "items_total": items_total,
            "sample_post_id": post_id,
        }
        try:
            snapshot = json.dumps(receipt | {"rss_xml": xml}, ensure_ascii=False)
            await self.env.RSS_KV.put(SNAPSHOT_KEY, snapshot)
        except Exception:
            return json_response({"error": "kv_write_failed"}, status=503)
        return json_response(receipt, status=201)
