"""Fetch enabled artists' FxTwitter timelines and publish one JSON snapshot."""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hmac import compare_digest
from html import escape
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import urlsplit

from workers import Response, WorkerEntrypoint, fetch

MEMBERS_URL = "https://raw.githubusercontent.com/tonyu2129/Meridian-Schedule/main/data/members.json"
FXTWITTER_URL = "https://api.fxtwitter.com/2/profile"
SNAPSHOT_KEY = "meridian-rss.json"
REQUEST_TIMEOUT = 15
REQUEST_INTERVAL = 1
RETRY_INTERVAL = 60
MAX_ATTEMPTS = 3
CRON_MAX_SECONDS = 15 * 60
SNAPSHOT_TIME_RESERVE = 15
POSTS_PER_MEMBER = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TAIPEI = timezone(timedelta(hours=8))
JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}
USERNAME = re.compile(r"[A-Za-z0-9_]+")
POST_PATH = re.compile(r"/(?P<author>[A-Za-z0-9_]+)/status/(?P<post_id>[0-9]+)/?")
HTML_WHITESPACE = re.compile(r"[ \t\r\n\f]+")


def json_response(value, *, status=200, headers=None):
    return Response(
        json.dumps(value, ensure_ascii=False),
        status=status,
        headers=JSON_HEADERS | (headers or {}),
    )


def is_post_image(source):
    if not isinstance(source, str):
        return False
    try:
        url = urlsplit(source)
    except ValueError:
        return False
    return url.scheme == "https" and url.netloc == "pbs.twimg.com" and url.path.startswith("/media/")


class PostDescription(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text_parts = []
        self.images = []
        self.in_post = True

    def handle_starttag(self, tag, attrs):
        if tag in {"hr", "blockquote"}:
            self.in_post = False
        if not self.in_post:
            return
        if tag == "br":
            self.text_parts.append("\n")
        if tag == "img":
            source = dict(attrs).get("src")
            if is_post_image(source):
                self.images.append(source)

    def handle_endtag(self, tag):
        if self.in_post and tag == "p":
            self.text_parts.append("\n")

    def handle_data(self, data):
        if self.in_post:
            self.text_parts.append(HTML_WHITESPACE.sub(" ", data))

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.text_parts).splitlines()).strip()


def legacy_description(value):
    # Older KV snapshots stored description tags as nested JSON objects.
    if isinstance(value, str):
        return escape(value).replace("\n", "<br>")
    if not isinstance(value, dict):
        return ""
    parts = [legacy_description(value.get("#text"))]
    for tag, children in value.items():
        if tag.startswith(("@", "#")):
            continue
        for child in children if isinstance(children, list) else [children]:
            if tag == "img" and isinstance(child, dict):
                src = child.get("@src", "")
                if isinstance(src, str):
                    parts.append(f'<img src="{escape(src)}">')
            else:
                parts.append(f"<{tag}>{legacy_description(child)}</{tag}>")
    return "".join(parts)


def normalize_post(item, account, feed_host):
    if not isinstance(item, dict):
        raise ValueError("Invalid RSS item")
    title = item.get("title") or ""
    if not isinstance(title, str):
        raise ValueError("Invalid post title")
    is_pinned = title.startswith("Pinned:")
    if title.removeprefix("Pinned:").lstrip().startswith(("RT ", "RT:", "R to @")):
        return None

    creator = item.get("dc:creator")
    if isinstance(creator, dict):
        creator = creator.get("#text")
    if not isinstance(creator, str) or creator.strip().removeprefix("@").casefold() != account.casefold():
        return None

    raw_link = item.get("link")
    if not isinstance(raw_link, str):
        raise ValueError("Missing post link")
    link = urlsplit(raw_link.strip())
    match = POST_PATH.fullmatch(link.path)
    if link.scheme != "https" or link.netloc.casefold() not in {feed_host, "x.com"} or match is None:
        raise ValueError("Invalid post link")
    if match["author"].casefold() != account.casefold():
        raise ValueError("Post link does not match the account")

    post_id = match["post_id"]
    guid = item.get("guid")
    if isinstance(guid, dict):
        guid = guid.get("#text")
    if isinstance(guid, str) and guid.isascii() and guid.isdecimal() and guid != post_id:
        raise ValueError("GUID does not match the post ID")

    raw_date = item.get("pubDate")
    if not isinstance(raw_date, str):
        raise ValueError("Missing publication time")
    published_at = parsedate_to_datetime(raw_date)
    if published_at.tzinfo is None:
        raise ValueError("Publication time is missing a timezone")

    html = item.get("description")
    description = PostDescription()
    description.feed(html if isinstance(html, str) else legacy_description(html))
    description.close()
    text = description.text()
    if not text and not description.images:
        raise ValueError("Post has no text or photos")

    return {
        "post_id": post_id,
        "author": account,
        "published_at": published_at.astimezone(TAIPEI).isoformat(),
        "text": text,
        "image_urls": list(dict.fromkeys(description.images)),
        "source_url": f"https://x.com/{account}/status/{post_id}",
        "is_pinned": is_pinned,
    }


def summarize_posts(items, parse_item):
    posts = {}
    warnings = []
    for index, item in enumerate(items, start=1):
        try:
            post = parse_item(item)
        except (OverflowError, ValueError) as error:
            warnings.append(f"Post {index}: {error}")
            continue
        if post is not None:
            posts.setdefault(post["post_id"], post)
    ordered = sorted(posts.values(), key=lambda post: (post["published_at"], post["post_id"]), reverse=True)
    return {"items_total": len(items), "posts": ordered[:POSTS_PER_MEMBER], "warnings": warnings}


def normalize_legacy_channel(channel, account):
    raw_link = channel.get("link") if isinstance(channel, dict) else None
    if not isinstance(raw_link, str):
        raise ValueError("RSS is missing the channel link")
    profile = urlsplit(raw_link.strip())
    if profile.scheme != "https" or not profile.netloc or profile.path.strip("/").casefold() != account.casefold():
        raise ValueError("RSS channel account does not match")
    host = profile.netloc.casefold()
    return summarize_posts(channel.get("item", []), lambda item: normalize_post(item, account, host))


def normalize_fxtwitter_post(item, account):
    if not isinstance(item, dict):
        raise ValueError("Invalid FxTwitter post")
    if item.get("reposted_by") or item.get("replying_to"):
        return None

    author = item.get("author")
    screen_name = author.get("screen_name") if isinstance(author, dict) else None
    if not isinstance(screen_name, str) or screen_name.casefold() != account.casefold():
        raise ValueError("Post author does not match the account")
    post_id = item.get("id")
    if not isinstance(post_id, str) or not post_id.isascii() or not post_id.isdecimal():
        raise ValueError("Invalid post ID")

    timestamp = item.get("created_timestamp")
    if type(timestamp) not in (int, float):
        raise ValueError("Missing publication time")
    try:
        published_at = datetime.fromtimestamp(timestamp, TAIPEI)
    except (OverflowError, OSError, ValueError) as error:
        raise ValueError("Publication time is out of range") from error

    raw_text = item.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    media = item.get("media")
    photos = media.get("photos") if isinstance(media, dict) else None
    image_urls = []
    if isinstance(photos, list):
        for photo in photos:
            source = photo.get("url") if isinstance(photo, dict) else None
            if is_post_image(source):
                image_urls.append(source)
    if not text and not image_urls:
        raise ValueError("Post has no text or photos")

    return {
        "post_id": post_id,
        "author": account,
        "published_at": published_at.isoformat(),
        "text": text,
        "image_urls": list(dict.fromkeys(image_urls)),
        "source_url": f"https://x.com/{account}/status/{post_id}",
        "is_pinned": item.get("is_pinned") is True,
    }


def parse_fxtwitter(raw, account):
    if len(raw.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ValueError("FxTwitter response exceeds the maximum size")
    payload = json.loads(raw)
    items = payload.get("results") if isinstance(payload, dict) and payload.get("code") == 200 else None
    if not isinstance(items, list):
        raise ValueError("Invalid FxTwitter timeline")
    summary = summarize_posts(items, lambda item: normalize_fxtwitter_post(item, account))
    if summary["warnings"] and not summary["posts"]:
        raise ValueError("FxTwitter timeline has no usable posts")
    return summary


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
    previous = {}
    for feed in snapshot["feeds"]:
        existing = {"collected_at": snapshot["collected_at"]} | feed
        rss = existing.pop("rss", None)
        if rss is not None:
            existing.update(normalize_legacy_channel(rss["channel"], existing["account"]))
        previous[existing["member_id"], existing["account"]] = existing
    return previous


def can_retry_http(upstream):
    if upstream.status not in {408, 429} and upstream.status < 500:
        return False
    retry_after = upstream.headers.get("Retry-After")
    if not retry_after:
        return True
    if retry_after.strip().isascii() and retry_after.strip().isdecimal():
        return int(retry_after) <= RETRY_INTERVAL
    try:
        earliest = parsedate_to_datetime(retry_after)
    except ValueError:
        return False
    return earliest.tzinfo is not None and earliest <= datetime.now(TAIPEI) + timedelta(seconds=RETRY_INTERVAL)


async def fetch_feed(member):
    member_id, account = member
    source_url = f"{FXTWITTER_URL}/{account}/statuses?count={POSTS_PER_MEMBER}"
    feed = {"member_id": member_id, "account": account, "source_url": source_url}
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            upstream = await fetch(source_url, headers={"Accept": "application/json", "User-Agent": "Meridian-Schedule"})
            if upstream.status != 200:
                return feed | {"error": "upstream_http_error", "upstream_status": upstream.status}, can_retry_http(upstream)
            raw = await upstream.text()
    except Exception:
        return feed | {"error": "upstream_fetch_failed"}, True

    try:
        return feed | parse_fxtwitter(raw, account), False
    except ValueError:
        return feed | {"error": "invalid_fxtwitter_response"}, False


async def collect_feeds(members, *, deadline):
    results = []
    for index, member in enumerate(members):
        if index:
            await asyncio.sleep(REQUEST_INTERVAL)
        remaining = len(members) - index - 1
        # Reserve time for one attempt per remaining member before taking another retry.
        retry_deadline = deadline - remaining * (REQUEST_INTERVAL + REQUEST_TIMEOUT)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result, retryable = await fetch_feed(member)
            if not retryable or attempt == MAX_ATTEMPTS:
                break
            if monotonic() + RETRY_INTERVAL + REQUEST_TIMEOUT > retry_deadline:
                break
            await asyncio.sleep(RETRY_INTERVAL)
        results.append(result)
    return results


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
        deadline = monotonic() + CRON_MAX_SECONDS - SNAPSHOT_TIME_RESERVE
        receipt, status = await self.update_snapshot(deadline=deadline)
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

    async def update_snapshot(self, *, deadline=float("inf")):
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

        results = await collect_feeds(members, deadline=deadline)
        feeds = [result for result in results if "posts" in result]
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
            updated_at = collected_at
            if previous is not None and previous.get("posts") == feed["posts"]:
                if previous.get("source_url") == feed["source_url"]:
                    continue
                updated_at = previous["collected_at"]
            feeds_by_member[member] = feed | {"collected_at": updated_at}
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
