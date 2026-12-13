"""Firecrawl v2 API contract tests (stdlib unittest, no network).

Firecrawl retired its v1 API on 10 Dec 2026 (v1 /map answers 410 Gone). These tests pin:
  - every call goes to /v2/* and never /v1/*
  - /v2/map's `links` objects ({url, title, description}) become plain URL strings
  - the credit preflight (GET /v2/team/credit-usage): ok, low, exhausted, invalid key
  - a 402 anywhere raises FirecrawlCreditsExhausted, is never retried, and stops the run
  - batch submit sends ignoreInvalidURLs, and maxAge 0 only on --force-refresh
  - redirect aliases (301 to another page we have, or off-site) are dropped
  - the key loader prefers the Windows User variable over a stale inherited value

Run from anywhere:
    python -m unittest discover -s skills/website-to-skill-folder/scripts/tests
"""
import os
import sys
import unittest
from unittest import mock

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
sys.dont_write_bytecode = True
import pipeline  # noqa: E402


class FakeResp:
    def __init__(self, status=200, body=None, url="https://api.firecrawl.dev/v2/x", method="POST"):
        self.status_code = status
        self._body = body if body is not None else {}
        self.url = url
        self.text = str(self._body)
        self.request = mock.Mock(method=method)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)


def _no_sleep_retry():
    """Make tenacity retries instant for this test."""
    return mock.patch("time.sleep", lambda *_a, **_k: None)


class MapV2Tests(unittest.TestCase):
    def test_map_posts_to_v2_and_flattens_link_objects(self):
        body = {"success": True, "links": [
            {"url": "https://ex.com/", "title": "Home"},
            {"url": "https://ex.com/about", "description": "About us"},
            "https://ex.com/legacy-string",
            {"url": "https://ex.com/about"},  # duplicate
            {"title": "no url"},
        ]}
        with mock.patch.object(pipeline.requests, "post", return_value=FakeResp(200, body)) as post:
            urls = pipeline._map_website_api_call("https://ex.com", "fc-x", 5000)
        self.assertEqual(urls, ["https://ex.com/", "https://ex.com/about", "https://ex.com/legacy-string"])
        called_url = post.call_args.args[0]
        self.assertEqual(called_url, "https://api.firecrawl.dev/v2/map")
        payload = post.call_args.kwargs["json"]
        self.assertTrue(payload["ignoreCache"])
        self.assertFalse(payload["includeSubdomains"])
        self.assertEqual(payload["sitemap"], "include")
        self.assertNotIn("sitemapOnly", payload)

    def test_map_collapses_http_https_duplicates(self):
        links = [{"url": "http://ex.com/p/1"}, {"url": "https://ex.com/a"}, {"url": "https://ex.com/p/1"}]
        self.assertEqual(pipeline.links_to_urls(links), ["https://ex.com/p/1", "https://ex.com/a"])

    def test_map_402_raises_credits_exhausted_without_retry(self):
        with _no_sleep_retry(), mock.patch.object(
            pipeline.requests, "post", return_value=FakeResp(402, {"error": "Payment required"})
        ) as post:
            with self.assertRaises(pipeline.FirecrawlCreditsExhausted):
                pipeline._map_website_api_call("https://ex.com", "fc-x", 10)
        self.assertEqual(post.call_count, 1)

    def test_no_v1_endpoint_left_in_source(self):
        src = open(pipeline.__file__, encoding="utf-8").read()
        self.assertNotIn("}/v1/", src)
        self.assertNotIn("firecrawl.dev/v1", src)


class CreditTests(unittest.TestCase):
    def _get(self, status, body=None):
        return mock.patch.object(pipeline.requests, "get", return_value=FakeResp(status, body, method="GET"))

    def test_credit_usage_ok(self):
        body = {"success": True, "data": {"remainingCredits": 1234, "planCredits": 5000,
                                          "billingPeriodEnd": "2027-01-01T00:00:00Z"}}
        with self._get(200, body) as get:
            info = pipeline.get_remaining_credits("fc-x")
        self.assertEqual(get.call_args.args[0], "https://api.firecrawl.dev/v2/team/credit-usage")
        self.assertEqual(info["status"], "ok")
        self.assertEqual(info["remaining"], 1234)
        self.assertEqual(info["plan"], 5000)

    def test_credit_usage_zero_is_no_credits(self):
        with self._get(200, {"success": True, "data": {"remainingCredits": 0}}):
            self.assertEqual(pipeline.get_remaining_credits("fc-x")["status"], "no-credits")

    def test_credit_usage_402_and_401(self):
        with self._get(402, {"error": "Payment required"}):
            self.assertEqual(pipeline.get_remaining_credits("fc-x")["status"], "no-credits")
        with self._get(401, {"error": "Unauthorized"}):
            self.assertEqual(pipeline.get_remaining_credits("fc-x")["status"], "invalid-key")

    def test_credit_usage_network_error_is_unknown_not_fatal(self):
        import requests
        with _no_sleep_retry(), mock.patch.object(
            pipeline.requests, "get", side_effect=requests.exceptions.ConnectionError("down")
        ):
            info = pipeline.get_remaining_credits("fc-x")
        self.assertEqual(info["status"], "unknown")

    def test_validate_exits_4_when_exhausted(self):
        with self._get(200, {"success": True, "data": {"remainingCredits": 0}}), \
                mock.patch("builtins.print"):
            with self.assertRaises(SystemExit) as cm:
                pipeline.validate_api_key("fc-x")
        self.assertEqual(cm.exception.code, pipeline.EXIT_NO_CREDITS)

    def test_validate_exits_1_on_invalid_key(self):
        with self._get(401, {}), mock.patch("builtins.print"):
            with self.assertRaises(SystemExit) as cm:
                pipeline.validate_api_key("fc-x")
        self.assertEqual(cm.exception.code, 1)

    def test_validate_passes_and_warns_when_low(self):
        with self._get(200, {"success": True, "data": {"remainingCredits": 10}}), \
                mock.patch("builtins.print") as pr:
            info = pipeline.validate_api_key("fc-x")
        self.assertEqual(info["remaining"], 10)
        self.assertTrue(any("Low" in str(c) for c in pr.call_args_list))

    def test_require_credits_stops_when_short(self):
        with self._get(200, {"success": True, "data": {"remainingCredits": 40}}), \
                mock.patch("builtins.print"):
            with self.assertRaises(SystemExit) as cm:
                pipeline.require_credits("fc-x", needed=50)
        self.assertEqual(cm.exception.code, pipeline.EXIT_NO_CREDITS)

    def test_require_credits_ok_when_enough_or_unknown(self):
        with self._get(200, {"success": True, "data": {"remainingCredits": 500}}):
            pipeline.require_credits("fc-x", needed=50)  # no exit
        with self._get(500, {}), _no_sleep_retry():
            pipeline.require_credits("fc-x", needed=50)  # unknown never blocks


class CreditFloorTests(unittest.TestCase):
    """Issue 9: a full re-scrape that the key could pay for still drained a shared key
    below the floor the run was told to keep. The floor stops it before any scrape."""

    def _get(self, remaining):
        return mock.patch.object(pipeline.requests, "get", return_value=FakeResp(
            200, {"success": True, "data": {"remainingCredits": remaining}}, method="GET"))

    def test_floor_stops_a_run_the_key_could_pay_for(self):
        # The 13 Dec case: ~4,600 left, a ~1,525-credit full run, a 4,000 floor.
        with self._get(4600), mock.patch("builtins.print") as pr:
            with self.assertRaises(SystemExit) as cm:
                pipeline.require_credits("fc-x", needed=1525, min_credits=4000, pages=305, full=True)
        self.assertEqual(cm.exception.code, pipeline.EXIT_NO_CREDITS)
        out = " ".join(str(c) for c in pr.call_args_list)
        self.assertIn("credit floor", out)
        self.assertIn("full re-scrape", out)

    def test_no_floor_keeps_old_behaviour(self):
        with self._get(4600), mock.patch("builtins.print"):
            pipeline.require_credits("fc-x", needed=1525)  # no exit
            pipeline.require_credits("fc-x", needed=1525, min_credits=0)  # no exit

    def test_run_that_stays_above_floor_proceeds(self):
        with self._get(4600), mock.patch("builtins.print") as pr:
            pipeline.require_credits("fc-x", needed=90, min_credits=4000, pages=18, full=False)
        self.assertTrue(any("incremental" in str(c) and "4510 left after" in str(c)
                            for c in pr.call_args_list))

    def test_unknown_balance_never_blocks_even_with_floor(self):
        with mock.patch.object(pipeline.requests, "get", return_value=FakeResp(500, {}, method="GET")), \
                _no_sleep_retry(), mock.patch("builtins.print"):
            pipeline.require_credits("fc-x", needed=1525, min_credits=4000)  # no exit

    def test_short_still_wins_over_floor(self):
        self.assertEqual(pipeline.credit_verdict(100, 150, 4000), "short")
        self.assertEqual(pipeline.credit_verdict(4600, 1525, 4000), "floor")
        self.assertEqual(pipeline.credit_verdict(4600, 1525, 0), "ok")
        self.assertEqual(pipeline.credit_verdict(None, 1525, 4000), "ok")

    def test_floor_from_flag_env_or_default(self):
        with mock.patch.dict(os.environ, {"FIRECRAWL_MIN_CREDITS": "3000"}):
            self.assertEqual(pipeline.resolve_min_credits(None), 3000)
            self.assertEqual(pipeline.resolve_min_credits(500), 500)  # flag wins
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(pipeline.resolve_min_credits(None), 0)
        with mock.patch.dict(os.environ, {"FIRECRAWL_MIN_CREDITS": "lots"}):
            with self.assertRaises(SystemExit):
                pipeline.resolve_min_credits(None)
        with self.assertRaises(SystemExit):
            pipeline.resolve_min_credits(-1)

    def test_cli_flag_reaches_config(self):
        argv = ["pipeline.py", "https://example.com", "--dry-run", "--min-credits", "4000", "--no-install"]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {}, clear=False):
            cfg = pipeline.parse_args()
        self.assertEqual(cfg.min_credits, 4000)


class BatchV2Tests(unittest.TestCase):
    def _submit(self, force):
        ok = FakeResp(200, {"success": True, "id": "b1", "invalidURLs": []})
        with mock.patch.object(pipeline.requests, "post", return_value=ok) as post:
            pipeline._batch_submit_api_call(["https://ex.com/a"], "fc-x", force)
        return post

    def test_batch_submit_v2_payload(self):
        post = self._submit(False)
        self.assertEqual(post.call_args.args[0], "https://api.firecrawl.dev/v2/batch/scrape")
        payload = post.call_args.kwargs["json"]
        self.assertTrue(payload["ignoreInvalidURLs"])
        self.assertNotIn("maxAge", payload)  # cached copies are fine for new pages
        fmt = [f for f in payload["formats"] if isinstance(f, dict)]
        self.assertEqual(fmt[0]["type"], "json")
        self.assertIn("schema", fmt[0])

    def test_force_refresh_sends_max_age_zero(self):
        self.assertEqual(self._submit(True).call_args.kwargs["json"]["maxAge"], 0)

    def test_batch_scrape_402_propagates(self):
        import tempfile
        with tempfile.TemporaryDirectory() as ws, mock.patch("builtins.print"), \
                mock.patch.object(pipeline.requests, "post", return_value=FakeResp(402, {})):
            with self.assertRaises(pipeline.FirecrawlCreditsExhausted):
                pipeline.batch_scrape(["https://ex.com/a"], "fc-x", ws)

    def test_cancelled_batch_is_failed_not_hung(self):
        import tempfile
        ok = FakeResp(200, {"success": True, "id": "b1"})
        cancelled = FakeResp(200, {"status": "cancelled", "total": 1, "completed": 0}, method="GET")
        with tempfile.TemporaryDirectory() as ws, mock.patch("builtins.print"), \
                mock.patch("time.sleep"), \
                mock.patch.object(pipeline.requests, "post", return_value=ok), \
                mock.patch.object(pipeline.requests, "get", return_value=cancelled):
            pages = pipeline.batch_scrape(["https://ex.com/a"], "fc-x", ws)
            state = pipeline.load_state(ws)
        self.assertEqual(pages, [])
        b = next(iter(state["batches"].values()))
        self.assertEqual(b["status"], "failed")
        self.assertEqual(b["error"], "batch_cancelled")


def _pg(src, final=None, status=200, md="# Real\n\ntext"):
    meta = {"sourceURL": src, "statusCode": status, "title": "T"}
    if final:
        meta["url"] = final
    return {"metadata": meta, "markdown": md, "json": {}}


class RedirectTests(unittest.TestCase):
    def test_alias_of_known_page_is_dropped(self):
        pages = [_pg("https://ex.com/old", "https://ex.com/new/"), _pg("https://ex.com/new")]
        kept, dropped = pipeline.drop_error_pages(pages)
        self.assertEqual([p["metadata"]["sourceURL"] for p in kept], ["https://ex.com/new"])
        self.assertEqual(dropped[0][0], "https://ex.com/old")
        self.assertTrue(dropped[0][1].startswith("redirect"))

    def test_off_site_redirect_is_dropped(self):
        kept, dropped = pipeline.drop_error_pages([_pg("https://ex.com/shop", "https://other.com/")])
        self.assertEqual(kept, [])
        self.assertIn("off-site", dropped[0][1])

    def test_redirect_to_new_same_site_url_is_kept(self):
        kept, dropped = pipeline.drop_error_pages([_pg("https://ex.com/a", "https://ex.com/b")])
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_trivial_redirects_are_not_redirects(self):
        pages = [
            _pg("https://ex.com/a", "https://www.ex.com/a/"),
            _pg("http://ex.com/b", "https://ex.com/b#top"),
            _pg("https://ex.com/c"),
        ]
        kept, dropped = pipeline.drop_error_pages(pages)
        self.assertEqual(len(kept), 3)
        self.assertEqual(dropped, [])

    def test_404_still_wins(self):
        kept, dropped = pipeline.drop_error_pages([_pg("https://ex.com/x", status=404)])
        self.assertEqual(dropped, [("https://ex.com/x", "HTTP 404")])


class KeyLoadingTests(unittest.TestCase):
    def test_os_user_key_wins_over_stale_inherited(self):
        with mock.patch.object(pipeline, "os_user_key", return_value="fc-fresh"), \
                mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-stale"}), \
                mock.patch("builtins.print"):
            self.assertEqual(pipeline.get_api_key(), "fc-fresh")
            self.assertEqual(os.environ["FIRECRAWL_API_KEY"], "fc-fresh")

    def test_env_used_when_no_os_value(self):
        with mock.patch.object(pipeline, "os_user_key", return_value=None), \
                mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": " fc-env "}):
            self.assertEqual(pipeline.get_api_key(), "fc-env")

    def test_os_user_key_none_off_windows(self):
        with mock.patch.object(pipeline.sys, "platform", "linux"):
            self.assertIsNone(pipeline.os_user_key())


if __name__ == "__main__":
    unittest.main()
