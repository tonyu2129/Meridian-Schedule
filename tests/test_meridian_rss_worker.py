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
KOYUKI_TIMELINE = "https://api.fxtwitter.com/2/profile/Koyuki_TeRaz/statuses?count=20"
SACHI_TIMELINE = "https://api.fxtwitter.com/2/profile/Sachi_TeRaz/statuses?count=20"
MEMBERS = [
    {"id": "koyuki_teraz", "x_username": "Koyuki_TeRaz", "enabled": True},
    {"id": "sachi_teraz", "x_username": "Sachi_TeRaz", "enabled": True},
    {"id": "ksp", "x_username": "KSPKSP01", "enabled": False},
]


def fx_post(account="Koyuki_TeRaz", **fields):
    return {
        "id": "123",
        "author": {"screen_name": account},
        "created_timestamp": 1796630455,
        "text": "週表 & 測試",
        "media": {"photos": [{"url": "https://pbs.twimg.com/media/schedule.jpg"}]},
        **fields,
    }


def timeline(*posts, code=200):
    return json.dumps({"code": code, "results": posts})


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


class MeridianRssWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_worker()
        self.sleep = AsyncMock()
        self.module.asyncio = SimpleNamespace(timeout=self.module.asyncio.timeout, sleep=self.sleep)
        self.worker = self.module.Default()
        self.kv = SimpleNamespace(get=AsyncMock(return_value=None), put=AsyncMock())
        self.worker.env = SimpleNamespace(RSS_KV=self.kv, REFRESH_TOKEN="fixture-refresh")

    async def request(self, path, method="GET", *, authorized=False):
        headers = {"Authorization": "Bearer fixture-refresh"} if authorized else {}
        request = SimpleNamespace(url="https://worker.example.invalid" + path, method=method, headers=headers)
        return await self.worker.fetch(request)

    def set_sources(self, *, members=MEMBERS, first=None, second=None):
        if first is None:
            first = (200, timeline(fx_post()))
        if second is None:
            second = (200, timeline(fx_post("Sachi_TeRaz")))
        sources = {
            f"https://api.fxtwitter.com/2/profile/{member['x_username']}/statuses?count=20": (
                200, timeline(fx_post(member["x_username"])),
            )
            for member in members if member["enabled"]
        }
        sources.update({MEMBERS_URL: (200, json.dumps(members)), KOYUKI_TIMELINE: first, SACHI_TIMELINE: second})

        async def fetch_source(url, **kwargs):
            response = sources[url]
            if isinstance(response, list):
                response = response.pop(0)
            status, body, *headers = response
            if isinstance(body, Exception):
                raise body
            return SimpleNamespace(status=status, text=AsyncMock(return_value=body), headers=headers[0] if headers else {})

        self.module.fetch.side_effect = fetch_source

    async def run_scheduled(self):
        await self.worker.scheduled(SimpleNamespace(), SimpleNamespace(), None)

    async def test_refresh_publishes_normalized_posts_for_enabled_members(self):
        self.set_sources()
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        self.assertCountEqual(
            [call.args[0] for call in self.module.fetch.await_args_list], [MEMBERS_URL, KOYUKI_TIMELINE, SACHI_TIMELINE],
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
        self.assertEqual(first["source_url"], KOYUKI_TIMELINE)
        self.assertEqual(first["posts"], [{
            "post_id": "123",
            "author": "Koyuki_TeRaz",
            "published_at": "2026-12-07T16:00:55+08:00",
            "text": "週表 & 測試",
            "image_urls": ["https://pbs.twimg.com/media/schedule.jpg"],
            "source_url": "https://x.com/Koyuki_TeRaz/status/123",
            "is_pinned": False,
        }])
        self.assertEqual(data["feeds"][1]["posts"][0]["author"], "Sachi_TeRaz")
        self.assertEqual(json.loads(receipt.body)["collected_at"], data["collected_at"])

        self.kv.get.return_value = snapshot
        response = await self.request("/meridian-rss.json")
        self.assertEqual((response.status, response.body), (200, snapshot))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIsNone((await self.request("/meridian-rss.json", "HEAD")).body)

    async def test_scheduled_refresh_fetches_all_enabled_members_in_order(self):
        members = MEMBERS + [
            {"id": name.lower(), "x_username": name, "enabled": True}
            for name in ("MemberC", "MemberD", "MemberE")
        ]
        enabled = [member for member in members if member["enabled"]]
        self.set_sources(members=members)
        await self.run_scheduled()
        self.assertEqual(
            [call.args[0] for call in self.module.fetch.await_args_list],
            [MEMBERS_URL] + [f"https://api.fxtwitter.com/2/profile/{member['x_username']}/statuses?count=20" for member in enabled],
        )
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [1, 1, 1, 1])
        self.kv.put.assert_awaited_once()
        key, snapshot = self.kv.put.await_args.args
        self.assertEqual(key, "meridian-rss.json")
        data = json.loads(snapshot)
        self.assertEqual([feed["member_id"] for feed in data["feeds"]], [member["id"] for member in enabled])

    async def test_scheduled_refresh_retries_member_before_moving_to_next(self):
        self.set_sources(first=[(429, "rate limited"), (503, "unavailable"), (200, timeline(fx_post()))])
        await self.run_scheduled()
        self.assertEqual(
            [call.args[0] for call in self.module.fetch.await_args_list],
            [MEMBERS_URL, KOYUKI_TIMELINE, KOYUKI_TIMELINE, KOYUKI_TIMELINE, SACHI_TIMELINE],
        )
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [60, 60, 1])
        self.assertEqual(json.loads(self.kv.put.await_args.args[1])["errors"], [])

    async def test_scheduled_refresh_reserves_time_for_later_members_and_snapshot(self):
        self.set_sources(first=(503, "unavailable"))
        with patch.object(self.module, "monotonic", side_effect=[0, 800]):
            await self.run_scheduled()
        self.assertEqual(
            [call.args[0] for call in self.module.fetch.await_args_list],
            [MEMBERS_URL, KOYUKI_TIMELINE, SACHI_TIMELINE],
        )
        self.sleep.assert_awaited_once_with(1)
        data = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual([feed["member_id"] for feed in data["feeds"]], ["sachi_teraz"])
        self.assertEqual([error["member_id"] for error in data["errors"]], ["koyuki_teraz"])

    async def test_refresh_changes_only_timestamps_for_updated_feeds(self):
        old_time = "2026-12-07T16:00:00+08:00"
        updated_time = "2026-12-07T17:00:00+08:00"
        manual_time = "2026-12-07T17:30:00+08:00"
        self.set_sources()
        with patch.object(self.module, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [datetime.fromisoformat(time) for time in (old_time, updated_time, manual_time)]
            await self.run_scheduled()
            self.kv.get.return_value = self.kv.put.await_args.args[1]
            previous = json.loads(self.kv.get.return_value)

            self.set_sources(first=(200, timeline(fx_post(text="週表已更新"))))
            await self.run_scheduled()
            self.kv.get.return_value = self.kv.put.await_args.args[1]
            updated = json.loads(self.kv.get.return_value)

            manual = await self.request("/refresh", "POST", authorized=True)
            self.assertEqual(manual.status, 201, manual.body)

        self.assertEqual([feed["collected_at"] for feed in previous["feeds"]], [old_time, old_time])
        first, second = updated["feeds"]
        self.assertEqual(first["collected_at"], updated_time)
        self.assertEqual(first["posts"][0]["text"], "週表已更新")
        self.assertEqual(second, previous["feeds"][1])
        manual_snapshot = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual(manual_snapshot["collected_at"], manual_time)
        self.assertEqual(manual_snapshot["feeds"], updated["feeds"])

    async def test_scheduled_refresh_preserves_legacy_feed_if_its_fetch_fails(self):
        self.set_sources()
        await self.request("/refresh", "POST", authorized=True)
        previous = json.loads(self.kv.put.await_args.args[1])
        previous["collected_at"] = "2026-12-07T16:00:00+08:00"
        normalized = previous["feeds"]
        previous["feeds"] = []
        for feed in normalized:
            account = feed["account"]
            rss = {"channel": {
                "link": f"https://nitter.gq/{account}",
                "item": [{
                    "link": f"https://nitter.gq/{account}/status/123",
                    "pubDate": "Mon, 07 Dec 2026 08:00:55 GMT",
                    "dc:creator": f"@{account}",
                    "description": {"p": "週表 & 測試", "img": {"@src": "https://pbs.twimg.com/media/schedule.jpg"}},
                }],
            }}
            previous["feeds"].append({
                "member_id": feed["member_id"], "account": account, "source_url": f"https://nitter.gq/{account}/rss", "rss": rss,
            })
        self.kv.get.return_value = json.dumps(previous)

        self.set_sources(second=(429, "rate limited", {"Retry-After": "120"}))
        self.sleep.reset_mock()
        await self.run_scheduled()

        data = json.loads(self.kv.put.await_args.args[1])
        self.assertEqual((data["members_total"], data["feeds_total"]), (2, 2))
        expected = [feed | {"collected_at": previous["collected_at"]} for feed in normalized]
        expected[1]["source_url"] = "https://nitter.gq/Sachi_TeRaz/rss"
        self.assertEqual(data["feeds"], expected)
        self.sleep.assert_awaited_once_with(1)
        self.assertEqual([(error["account"], error["upstream_status"]) for error in data["errors"]], [
            ("Sachi_TeRaz", 429),
        ])

    async def test_scheduled_refresh_reports_failure_without_overwriting_snapshot(self):
        self.set_sources(first=(429, "rate limited"), second=(200, TimeoutError("source timed out")))
        logs = StringIO()
        with redirect_stdout(logs), self.assertRaisesRegex(RuntimeError, "all_feeds_failed"):
            await self.run_scheduled()
        self.assertEqual(
            [call.args[0] for call in self.module.fetch.await_args_list],
            [MEMBERS_URL] + [KOYUKI_TIMELINE] * 3 + [SACHI_TIMELINE] * 3,
        )
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [60, 60, 1, 60, 60])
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
            await self.run_scheduled()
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
            "member_id": "sachi_teraz", "account": "Sachi_TeRaz", "source_url": SACHI_TIMELINE,
            "error": "upstream_http_error", "upstream_status": 403,
        }])

    async def test_refresh_keeps_only_posts_by_the_feed_account(self):
        body = timeline(
            fx_post(),
            fx_post("Other", id="124", reposted_by={"screen_name": "Koyuki_TeRaz"}),
            fx_post(id="125", replying_to={"screen_name": "Other"}),
            fx_post("Other", id="126"),
            fx_post(id="127", created_timestamp=1796630456, quote={"id": "124"}),
        )
        self.set_sources(members=MEMBERS[:1], first=(200, body))
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        snapshot = json.loads(self.kv.put.await_args.args[1])
        feed = snapshot["feeds"][0]
        self.assertEqual([post["post_id"] for post in feed["posts"]], ["127", "123"])
        self.assertEqual(len(feed["warnings"]), 1)

    def test_timeline_keeps_latest_twenty_unique_posts(self):
        items = [
            fx_post(id=str(200 + second), created_timestamp=1796630400 + second)
            for second in range(21)
        ]
        items[-1]["is_pinned"] = True
        items.append(items[-1] | {"is_pinned": False})

        feed = self.module.parse_fxtwitter(timeline(*items), "Koyuki_TeRaz")
        self.assertEqual(feed["items_total"], 22)
        self.assertEqual([post["post_id"] for post in feed["posts"]], [str(post_id) for post_id in range(220, 200, -1)])
        self.assertTrue(feed["posts"][0]["is_pinned"])

    async def test_refresh_extracts_text_and_unique_post_images_excluding_quote_media(self):
        original = fx_post(
            text="第一行\n第二行\n\n第三行",
            media={"photos": [
                {"url": "https://pbs.twimg.com/media/one.jpg"},
                {"url": "https://pbs.twimg.com/media/two.jpg"},
                {"url": "https://pbs.twimg.com/media/one.jpg"},
                {"url": "https://pbs.twimg.com/card_img/preview.jpg"},
            ]},
            quote=fx_post("Other", media={"photos": [{"url": "https://pbs.twimg.com/media/quoted.jpg"}]}),
        )
        self.set_sources(members=MEMBERS[:1], first=(200, timeline(original)))
        receipt = await self.request("/refresh", "POST", authorized=True)
        self.assertEqual(receipt.status, 201, receipt.body)
        snapshot = json.loads(self.kv.put.await_args.args[1])
        post = snapshot["feeds"][0]["posts"][0]
        self.assertEqual(post["text"], "第一行\n第二行\n\n第三行")
        self.assertEqual(post["image_urls"], [
            "https://pbs.twimg.com/media/one.jpg", "https://pbs.twimg.com/media/two.jpg",
        ])

    async def test_all_feeds_failing_preserves_the_previous_snapshot(self):
        for body, status, expected in [
            ("<html>challenge</html>", 200, "invalid_fxtwitter_response"),
            (timeline(fx_post("Other")), 200, "invalid_fxtwitter_response"),
            (timeline(code=403), 200, "invalid_fxtwitter_response"),
            ('{"code":200}', 200, "invalid_fxtwitter_response"),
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
