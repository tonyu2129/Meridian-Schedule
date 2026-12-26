"""Fetch enabled artists' RSS feeds and publish one JSON snapshot."""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

import xmltodict
from bs4 import BeautifulSoup, CData, NavigableString, ParserRejectedMarkup, Tag
from workers import Response, WorkerEntrypoint, fetch

MEMBERS_URL = "https://raw.githubusercontent.com/tonyu2129/Meridian-Schedule/main/data/members.json"
NITTER_URL = "https://nitter.gq"
SNAPSHOT_KEY = "meridian-rss.json"
REQUEST_TIMEOUT = 15
MAX_CONCURRENT_FEEDS = 4
SCHEDULED_FEEDS_PER_HOUR = 2
MILLISECONDS_PER_HOUR = 60 * 60 * 1000
MAX_RSS_BYTES = 2 * 1024 * 1024
MAX_XML_DEPTH = 64
TAIPEI = timezone(timedelta(hours=8))
JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}
USERNAME = re.compile(r"[A-Za-z0-9_]+")
HTML_WHITESPACE = re.compile(r"[ \t\r\n\f]+")
XML_DOCTYPE = re.compile(r"\A(?:\s|\ufeff|<\?(?:(?!\?>).)*\?>|<!--(?:(?!-->).)*-->)*<!DOCTYPE\b", re.DOTALL)


def json_response(value, *, status=200, headers=None):
    return Response(
        json.dumps(value, ensure_ascii=False),
        status=status,
        headers=JSON_HEADERS | (headers or {}),
    )


def authored_items(items, account):
    expected = account.casefold()
    selected = []
    for item in items:
        if not isinstance(item, dict):
            continue
        creator = item.get("dc:creator")
        if isinstance(creator, dict):
            creator = creator.get("#text")
        if isinstance(creator, str) and creator.strip().removeprefix("@").casefold() == expected:
            selected.append(item)
    return selected


def add_tag(parent, name, value):
    if name not in parent:
        parent[name] = value
    elif isinstance(parent[name], list):
        parent[name].append(value)
    else:
        parent[name] = [parent[name], value]


def html_value(tag, depth=0):
    if depth >= MAX_XML_DEPTH:
        raise ValueError("Description exceeds the maximum nesting depth")

    fields = {f"@{name}": value for name, value in tag.attrs.items()}
    text_parts = []
    for child in tag.children:
        if isinstance(child, Tag):
            if child.name == "br":
                text_parts.append("\n")
                continue
            value = html_value(child, depth + 1)
            if value:
                add_tag(fields, child.name, value)
        elif type(child) in (NavigableString, CData):
            # HTML source can also have a formatting newline after a <br> tag.
            text_parts.append(HTML_WHITESPACE.sub(" ", child))

    text = "\n".join(line.strip() for line in "".join(text_parts).split("\n"))
    if fields and text:
        fields["#text"] = text
    return fields or text


def expand_description(description):
    if not isinstance(description, str) or "<" not in description:
        return description
    try:
        soup = BeautifulSoup(description, "html.parser", multi_valued_attributes=None)
        return html_value(soup) if soup.find(True) else description
    except (ParserRejectedMarkup, ValueError):
        return description


def check_xml_depth(path, key, value):
    if len(path) > MAX_XML_DEPTH:
        raise ValueError("RSS exceeds the maximum nesting depth")
    return key, value


def parse_rss(xml, account):
    if len(xml.encode("utf-8")) > MAX_RSS_BYTES:
        raise ValueError("RSS exceeds the maximum size")

    if XML_DOCTYPE.match(xml):
        raise ValueError("RSS must not contain a document type")

    document = xmltodict.parse(xml, force_list=("item",), postprocessor=check_xml_depth)

    rss = document.get("rss")
    channel = rss.get("channel") if isinstance(rss, dict) else None
    link = channel.get("link") if isinstance(channel, dict) else None
    if not isinstance(link, str):
        raise ValueError("RSS is missing the channel link")
    profile = urlsplit(link.strip())
    if profile.scheme != "https" or profile.path.strip("/").casefold() != account.casefold():
        raise ValueError("RSS channel account does not match")
    channel["item"] = authored_items(channel.get("item", []), account)
    for item in channel["item"]:
        if "description" in item:
            item["description"] = expand_description(item["description"])
    return document


def enabled_members(raw):
    members = json.loads(raw)
    if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
        raise ValueError("Expected a list of members")

    enabled = []
    for member in members:
        if member.get("enabled") is not True:
            continue
        member_id = member.get("id")
        account = member.get("x_username")
        if not isinstance(member_id, str) or not member_id.strip():
            raise ValueError("Enabled member is missing its ID")
        if not isinstance(account, str) or not USERNAME.fullmatch(account):
            raise ValueError("Enabled member is missing a valid X username")
        enabled.append((member_id, account))
    return enabled


def previous_feeds(raw):
    if raw is None:
        return {}
    snapshot = json.loads(raw)
    return {
        (feed["member_id"], feed["account"]): {"collected_at": snapshot["collected_at"]} | feed
        for feed in snapshot["feeds"]
    }


async def fetch_feed(member, slots):
    member_id, account = member
    source_url = f"{NITTER_URL}/{account}/rss"
    feed = {"member_id": member_id, "account": account, "source_url": source_url}
    try:
        async with slots:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                upstream = await fetch(source_url, headers={"Accept": "application/rss+xml, application/xml"})
                if upstream.status != 200:
                    return feed | {"error": "upstream_http_error", "upstream_status": upstream.status}
                xml = await upstream.text()
    except Exception:
        return feed | {"error": "upstream_fetch_failed"}

    try:
        return feed | parse_rss(xml, account)
    except (ExpatError, ValueError):
        return feed | {"error": "invalid_rss"}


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

    async def scheduled(self, controller, env, ctx):
        # Delayed or retried invocations still use the original hourly slot.
        scheduled_hour = int(controller.scheduledTime) // MILLISECONDS_PER_HOUR
        receipt, status = await self.update_snapshot(scheduled_hour=scheduled_hour)
        if status != 201:
            log = {
                "event": "scheduled_rss_refresh_failed",
                "error": receipt["error"],
                "upstream_status": receipt.get("upstream_status"),
                "errors": [
                    {
                        "member_id": failure["member_id"],
                        "error": failure["error"],
                        "upstream_status": failure.get("upstream_status"),
                    }
                    for failure in receipt.get("errors", [])
                ],
            }
            if "exception_type" in receipt:
                log["exception_type"] = receipt["exception_type"]
            print(json.dumps(log))
            raise RuntimeError(f"Scheduled RSS refresh failed: {receipt['error']}")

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

        receipt, status = await self.update_snapshot()
        receipt.pop("exception_type", None)
        return json_response(receipt, status=status)

    async def update_snapshot(self, *, scheduled_hour=None):
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                upstream = await fetch(MEMBERS_URL, headers={"Accept": "application/json"})
                if upstream.status != 200:
                    return {"error": "members_fetch_failed", "upstream_status": upstream.status}, 502
                raw_members = await upstream.text()
        except Exception:
            return {"error": "members_fetch_failed"}, 502
        try:
            members = enabled_members(raw_members)
        except ValueError:
            return {"error": "invalid_members"}, 502

        targets = members
        if scheduled_hour is not None and members:
            start = scheduled_hour * SCHEDULED_FEEDS_PER_HOUR % len(members)
            targets = [
                members[(start + offset) % len(members)]
                for offset in range(min(SCHEDULED_FEEDS_PER_HOUR, len(members)))
            ]

        slots = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)
        results = await asyncio.gather(*(fetch_feed(member, slots) for member in targets))
        feeds = [result for result in results if "rss" in result]
        errors = [result for result in results if "error" in result]
        if errors and not feeds:
            return {"error": "all_feeds_failed", "errors": errors}, 502

        collected_at = datetime.now(TAIPEI).isoformat(timespec="seconds")
        feeds_by_member = {}
        if members:
            try:
                raw_snapshot = await self.env.RSS_KV.get(SNAPSHOT_KEY)
            except Exception as error:
                return {"error": "kv_read_failed", "exception_type": type(error).__name__}, 503
            try:
                feeds_by_member = previous_feeds(raw_snapshot)
            except (KeyError, TypeError, ValueError):
                return {"error": "invalid_snapshot"}, 503

        for feed in feeds:
            member = (feed["member_id"], feed["account"])
            previous = feeds_by_member.get(member)
            if previous is not None and previous.get("rss") == feed["rss"]:
                continue
            feeds_by_member[member] = feed | {"collected_at": collected_at}
        feeds = [feeds_by_member[member] for member in members if member in feeds_by_member]

        receipt = {
            "collected_at": collected_at,
            "members_total": len(members),
            "feeds_total": len(feeds),
            "errors": errors,
        }
        try:
            snapshot = json.dumps(receipt | {"feeds": feeds}, ensure_ascii=False)
            await self.env.RSS_KV.put(SNAPSHOT_KEY, snapshot)
        except Exception:
            return {"error": "kv_write_failed"}, 503
        return receipt, 201
