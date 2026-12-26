import importlib.util
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

WORKER_PATH = Path(__file__).resolve().parents[1] / "experiments" / "meridian-rss-worker" / "main.py"
MEMBERS_URL = "https://raw.githubusercontent.com/tonyu2129/Meridian-Schedule/main/data/members.json"
KOYUKI_RSS = "https://nitter.gq/Koyuki_TeRaz/rss"
SACHI_RSS = "https://nitter.gq/Sachi_TeRaz/rss"
MEMBERS = [
    {"id": "koyuki_teraz", "x_username": "Koyuki_TeRaz", "enabled": True},
    {"id": "sachi_teraz", "x_username": "Sachi_TeRaz", "enabled": True},
    {"id": "ksp", "x_username": "KSPKSP01", "enabled": False},
]
RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <atom:link href="https://nitter.gq/Koyuki_TeRaz/rss" rel="self" />
    <link>https://nitter.gq/Koyuki_TeRaz</link>
    <item>
      <link>https://nitter.gq/Koyuki_TeRaz/status/123</link>
      <pubDate>Mon, 07 Dec 2026 08:00:55 GMT</pubDate>
      <dc:creator>@Koyuki_TeRaz</dc:creator>
      <guid isPermaLink="false">123</guid>
      <category>週表</category><category>直播</category>
      <description><![CDATA[<p>週表 &amp; 測試</p><img src="https://pbs.twimg.com/media/schedule.jpg" />]]></description>
    </item>
  </channel>
</rss>"""


class Response:
    def __init__(self, body=None, *, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {}


def load_worker():
    runtime = ModuleType("workers")
    runtime.Response = Response
    runtime.WorkerEntrypoint = object
    runtime.fetch = AsyncMock()
    spec = importlib.util.spec_from_file_location("meridian_rss_worker", WORKER_PATH)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"workers": runtime}):
        spec.loader.exec_module(module)
    return module


@unittest.skipUnless(
    importlib.util.find_spec("bs4") and importlib.util.find_spec("xmltodict"),
    "Install the optional RSS Worker's dependencies to run its tests",
)
class MeridianRssWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_worker()
        self.worker = self.module.Default()
        self.kv = SimpleNamespace(get=AsyncMock(return_value=None), put=AsyncMock())
        self.worker.env = SimpleNamespace(RSS_KV=self.kv, REFRESH_TOKEN="fixture-refresh")

    async def request(self, path, method="GET", *, authorized=False):
        headers = {"Authorization": "Bearer fixture-refresh"} if authorized else {}
        request = SimpleNamespace(url="https://worker.example.invalid" + path, method=method, headers=headers)
        return await self.worker.fetch(request)

    def set_sources(self, *, members=MEMBERS, first=(200, RSS), second=None):
        if second is None:
            second = (200, RSS.replace("Koyuki_TeRaz", "Sachi_TeRaz"))
        sources = {
            f"https://nitter.gq/{member['x_username']}/rss": (200, RSS.replace("Koyuki_TeRaz", member["x_username"]))
            for member in members if member["enabled"]
        }
        sources.update({MEMBERS_URL: (200, json.dumps(members)), KOYUKI_RSS: first, SACHI_RSS: second})

        async def fetch_source(url, **kwargs):
            status, body = sources[url]
            if isinstance(body, Exception):
                raise body
            return SimpleNamespace(status=status, text=AsyncMock(return_value=body))

        self.module.fetch.side_effect = fetch_source

    async def run_scheduled(self, hour):
        controller = SimpleNamespace(scheduledTime=hour * 3_600_000)
        await self.worker.scheduled(controller, SimpleNamespace(), None)

    async def test_refresh_combines_enabled_feeds_preserving_xml_keys(self):
        self.set_sources()
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        self.assertCountEqual(
            [call.args[0] for call in self.module.fetch.await_args_list], [MEMBERS_URL, KOYUKI_RSS, SACHI_RSS],
        )
        self.kv.put.assert_awaited_once()
        key, snapshot = self.kv.put.await_args.args
        self.assertEqual(key, "meridian-rss.json")
        data = json.loads(snapshot)
        self.assertEqual(data["members_total"], 2)
        self.assertEqual(data["errors"], [])
        self.assertEqual([feed["member_id"] for feed in data["feeds"]], ["koyuki_teraz", "sachi_teraz"])
        first = data["feeds"][0]
        self.assertEqual(first["account"], "Koyuki_TeRaz")
        self.assertEqual(first["source_url"], KOYUKI_RSS)
        self.assertEqual(first["rss"]["@version"], "2.0")
        self.assertEqual(first["rss"]["@xmlns:dc"], "http://purl.org/dc/elements/1.1/")
        channel = first["rss"]["channel"]
        self.assertEqual(channel["atom:link"], {"@href": KOYUKI_RSS, "@rel": "self"})
        self.assertEqual(channel["item"], [{
            "link": "https://nitter.gq/Koyuki_TeRaz/status/123",
            "pubDate": "Mon, 07 Dec 2026 08:00:55 GMT",
            "dc:creator": "@Koyuki_TeRaz",
            "guid": {"@isPermaLink": "false", "#text": "123"},
            "category": ["週表", "直播"],
            "description": {
                "p": "週表 & 測試",
                "img": {"@src": "https://pbs.twimg.com/media/schedule.jpg"},
            },
        }])
        self.assertEqual(data["feeds"][1]["rss"]["channel"]["item"][0]["dc:creator"], "@Sachi_TeRaz")
        self.assertEqual(json.loads(receipt.body)["collected_at"], data["collected_at"])

        self.kv.get.return_value = snapshot
        response = await self.request("/meridian-rss.json")
        self.assertEqual((response.status, response.body), (200, snapshot))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIsNone((await self.request("/meridian-rss.json", "HEAD")).body)

    async def test_scheduled_refresh_rotates_pairs_and_merges_all_feeds(self):
        members = MEMBERS + [
            {"id": name.lower(), "x_username": name, "enabled": True}
            for name in ("MemberC", "MemberD", "MemberE")
        ]
        enabled = [member for member in members if member["enabled"]]
        member_ids = [member["id"] for member in enabled]
        self.set_sources(members=members)
        for hour, accounts, feeds_total in (
            (0, ("Koyuki_TeRaz", "Sachi_TeRaz"), 2),
            (1, ("MemberC", "MemberD"), 4),
            (2, ("MemberE", "Koyuki_TeRaz"), 5),
        ):
            with self.subTest(hour=hour):
                self.module.fetch.reset_mock()
                self.kv.put.reset_mock()
                await self.run_scheduled(hour)
                self.assertCountEqual(
                    [call.args[0] for call in self.module.fetch.await_args_list],
                    [MEMBERS_URL] + [f"https://nitter.gq/{account}/rss" for account in accounts],
                )
                self.kv.put.assert_awaited_once()
                key, snapshot = self.kv.put.await_args.args
                self.assertEqual(key, "meridian-rss.json")
                self.kv.get.return_value = snapshot
                data = json.loads(snapshot)
                self.assertEqual((data["members_total"], data["feeds_total"]), (5, feeds_total))
                self.assertEqual([feed["member_id"] for feed in data["feeds"]], member_ids[:feeds_total])

        self.module.fetch.reset_mock()
        manual = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(manual.status, 201, manual.body)
        self.assertCountEqual(
            [call.args[0] for call in self.module.fetch.await_args_list],
            [MEMBERS_URL] + [f"https://nitter.gq/{member['x_username']}/rss" for member in enabled],
        )

    async def test_refresh_changes_only_timestamps_for_updated_feeds(self):
        old_time = "2026-12-07T16:00:00+08:00"
        updated_time = "2026-12-07T17:00:00+08:00"
        manual_time = "2026-12-07T17:30:00+08:00"
        self.set_sources()
        with patch.object(self.module, "datetime") as clock:
            clock.now.side_effect = [datetime.fromisoformat(time) for time in (old_time, updated_time, manual_time)]
            await self.run_scheduled(0)
            self.kv.get.return_value = self.kv.put.await_args.args[1]
            previous = json.loads(self.kv.get.return_value)

            self.set_sources(first=(200, RSS.replace("週表 &amp; 測試", "週表已更新")))
            await self.run_scheduled(1)
            self.kv.get.return_value = self.kv.put.await_args.args[1]
            updated = json.loads(self.kv.get.return_value)

            manual = await self.request("/refresh", "POST", authorized=True)
            self.assertEqual(manual.status, 201, manual.body)

        self.assertEqual([feed["collected_at"] for feed in previous["feeds"]], [old_time, old_time])
        first, second = updated["feeds"]
        self.assertEqual(first["collected_at"], updated_time)
        self.assertEqual(first["rss"]["channel"]["item"][0]["description"]["p"], "週表已更新")
        self.assertEqual(second, previous["feeds"][1])
        manual_snapshot = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual(manual_snapshot["collected_at"], manual_time)
        self.assertEqual(manual_snapshot["feeds"], updated["feeds"])

    async def test_scheduled_refresh_preserves_legacy_feed_if_its_fetch_fails(self):
        renamed = {"id": "renamed", "x_username": "OldName", "enabled": True}
        self.set_sources(members=MEMBERS[:2] + [MEMBERS[2] | {"enabled": True}, renamed])
        await self.request("/refresh", "POST", authorized=True)
        previous = json.loads(self.kv.put.await_args.args[1])
        previous["collected_at"] = "2026-12-07T16:00:00+08:00"
        for feed in previous["feeds"]:
            feed.pop("collected_at")
        self.kv.get.return_value = json.dumps(previous)

        self.set_sources(members=MEMBERS + [renamed | {"x_username": "NewName"}], second=(429, "rate limited"))
        await self.run_scheduled(0)

        data = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual((data["members_total"], data["feeds_total"]), (3, 2))
        first, second = data["feeds"]
        self.assertEqual(first, previous["feeds"][0] | {"collected_at": previous["collected_at"]})
        self.assertEqual(second, previous["feeds"][1] | {"collected_at": previous["collected_at"]})
        self.assertEqual([(error["account"], error["upstream_status"]) for error in data["errors"]], [
            ("Sachi_TeRaz", 429),
        ])

    async def test_scheduled_refresh_reports_failure_without_overwriting_snapshot(self):
        self.set_sources(first=(429, "rate limited"), second=(200, TimeoutError("source timed out")))
        logs = StringIO()
        with redirect_stdout(logs), self.assertRaisesRegex(RuntimeError, "all_feeds_failed"):
            await self.run_scheduled(0)
        self.assertEqual(json.loads(logs.getvalue()), {
            "event": "scheduled_rss_refresh_failed",
            "error": "all_feeds_failed",
            "upstream_status": None,
            "errors": [
                {"member_id": "koyuki_teraz", "error": "upstream_http_error", "upstream_status": 429},
                {"member_id": "sachi_teraz", "error": "upstream_fetch_failed", "upstream_status": None},
            ],
        })
        self.kv.put.assert_not_awaited()

    async def test_scheduled_refresh_does_not_overwrite_an_unreadable_snapshot(self):
        self.set_sources()
        self.kv.get.side_effect = OSError("private exception details")
        logs = StringIO()
        with redirect_stdout(logs), self.assertRaisesRegex(RuntimeError, "kv_read_failed"):
            await self.run_scheduled(0)
        self.assertEqual(json.loads(logs.getvalue()), {
            "event": "scheduled_rss_refresh_failed",
            "error": "kv_read_failed",
            "upstream_status": None,
            "errors": [],
            "exception_type": "OSError",
        })
        self.kv.put.assert_not_awaited()

        manual = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual((manual.status, json.loads(manual.body)), (503, {"error": "kv_read_failed"}))
        self.kv.put.assert_not_awaited()

    async def test_refresh_keeps_available_feeds_and_names_the_failed_member(self):
        self.set_sources(second=(403, "blocked"))
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        data = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual([feed["member_id"] for feed in data["feeds"]], ["koyuki_teraz"])
        self.assertEqual(data["errors"], [{
            "member_id": "sachi_teraz", "account": "Sachi_TeRaz", "source_url": SACHI_RSS,
            "error": "upstream_http_error", "upstream_status": 403,
        }])

    async def test_refresh_keeps_only_posts_by_the_feed_account(self):
        items = """
          <item><title>RT: 其他作者</title><dc:creator>@Another_Artist</dc:creator></item>
          <item><title>作者不明</title></item>
          <item><title>本人回覆</title><dc:creator xml:lang="en"> @koyuki_teraz </dc:creator></item>
        """
        self.set_sources(members=MEMBERS[:1], first=(200, RSS.replace("</channel>", items + "</channel>")))
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        snapshot = json.loads(self.kv.put.await_args.args[1])
        posts = snapshot["feeds"][0]["rss"]["channel"]["item"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["link"], "https://nitter.gq/Koyuki_TeRaz/status/123")
        self.assertEqual(posts[1]["title"], "本人回覆")

    async def test_refresh_expands_nested_video_and_repeated_html_tags(self):
        html = (
            '<p>第一行<br>\n第二行<br/>\n<br>\n第三行</p>'
            '<video controls><source src="https://video.twimg.com/example.mp4"></video>'
            '<img src="https://pbs.twimg.com/media/one.jpg">'
            '<img src="https://pbs.twimg.com/media/two.jpg" />'
        )
        body = RSS.replace('<p>週表 &amp; 測試</p><img src="https://pbs.twimg.com/media/schedule.jpg" />', html)
        self.set_sources(members=MEMBERS[:1], first=(200, body))
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        snapshot = json.loads(self.kv.put.await_args.args[1])
        description = snapshot["feeds"][0]["rss"]["channel"]["item"][0]["description"]
        self.assertNotIn("#html", description)
        self.assertEqual(description["p"], "第一行\n第二行\n\n第三行")
        self.assertEqual(description["video"], {
            "@controls": "", "source": {"@src": "https://video.twimg.com/example.mp4"},
        })
        self.assertEqual(description["img"], [
            {"@src": "https://pbs.twimg.com/media/one.jpg"}, {"@src": "https://pbs.twimg.com/media/two.jpg"},
        ])

    async def test_all_feeds_failing_preserves_the_previous_snapshot(self):
        for body, status, expected in [
            ("<html>challenge</html>", 200, "invalid_rss"),
            (RSS.replace("Koyuki_TeRaz", "Other"), 200, "invalid_rss"),
            ("<!DOCTYPE rss>" + RSS.split("?>", 1)[1], 200, "invalid_rss"),
            ("blocked by source", 403, "upstream_http_error"),
            (OSError("private exception details"), 200, "upstream_fetch_failed"),
        ]:
            with self.subTest(expected=expected):
                self.set_sources(members=MEMBERS[:1], first=(status, body))
                response = await self.request("/refresh", "POST", authorized=True)
                self.assertEqual(response.status, 502)
                self.assertEqual(json.loads(response.body)["errors"][0]["error"], expected)
        self.kv.put.assert_not_awaited()

    async def test_public_routes_do_not_trigger_outbound_requests(self):
        self.assertEqual((await self.request("/meridian-rss.json")).status, 404)
        self.assertEqual((await self.request("/refresh", "POST")).status, 401)
        self.assertEqual((await self.request("/refresh")).status, 405)
        self.assertEqual((await self.request("/meridian-rss.json", "PUT")).status, 405)
        self.assertEqual((await self.request("/other")).status, 404)
        self.module.fetch.assert_not_awaited()

    async def test_reports_members_and_kv_failures_without_echoing_details(self):
        self.module.fetch.side_effect = OSError("private exception details")
        response = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual((response.status, json.loads(response.body)["error"]), (502, "members_fetch_failed"))
        self.assertNotIn("private exception details", response.body)
        self.kv.put.assert_not_awaited()

        self.set_sources()
        self.kv.put.side_effect = OSError("private exception details")
        response = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual((response.status, json.loads(response.body)["error"]), (503, "kv_write_failed"))
        self.assertNotIn("private exception details", response.body)

    async def test_explicitly_disabling_all_members_writes_empty_feeds(self):
        self.set_sources(members=MEMBERS[2:])
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        self.module.fetch.assert_awaited_once()
        data = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual((data["feeds"], data["errors"]), ([], []))
