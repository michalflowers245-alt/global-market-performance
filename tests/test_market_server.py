import base64
import csv
import gzip
import json
import re
import shutil
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import market_server as app


def ordinal(day_text):
    return (date.fromisoformat(day_text) - app.EPOCH).days


def synthetic_snapshot():
    series = {}
    for index, row in enumerate(app.SERIES):
        code, _, _, market, _, _ = row
        start = "1976-11-14" if code == "W5000" else (
            "2010-07-18" if market == "btc" else (
                "1990-12-19" if market == "cn" else "2000-01-03"
            )
        )
        series[code] = [
            [ordinal(start), 100.0 + index],
            [ordinal("2026-01-02"), 125.0 + index],
        ]
    return {
        "series": series,
        "metadata": app.SERIES,
        "early": [ordinal("2009-10-05"), 1 / 1309.03],
        "checked": int(time.time()),
        "issues": {},
    }


class MarketServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="global-market-test-")
        cls.root = Path(cls.temp.name)
        source = Path(__file__).resolve().parents[1]
        for name in ("market-chart.html", "market-chart.css", "market-chart.js"):
            shutil.copy2(source / name, cls.root / name)
        cls.root_patch = patch.object(app, "ROOT", cls.root)
        cls.snapshot_patch = patch.object(app, "SNAPSHOT", cls.root / "市场数据快照.json")
        cls.root_patch.start()
        cls.snapshot_patch.start()
        cls.snapshot = synthetic_snapshot()
        app.SNAPSHOT.write_text(json.dumps(cls.snapshot, ensure_ascii=False), encoding="utf-8")
        app.write_csv(cls.snapshot)
        current = int(datetime.now(timezone.utc).timestamp())
        quote_day = ordinal(datetime.now(timezone.utc).date().isoformat())
        items = {
            row[0]: {
                "value": cls.snapshot["series"][row[0]][-1][1],
                "time": current,
                "day": quote_day,
                "change": 0.01,
                "source": "Synthetic QA",
                "status": "合成示例",
                "reference": "仅用于离线测试",
            }
            for row in app.SERIES
        }
        (cls.root / "最近行情快照.json").write_text(
            json.dumps({"items": items, "errors": {}, "checked": current}),
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls):
        cls.snapshot_patch.stop()
        cls.root_patch.stop()
        cls.temp.cleanup()

    def test_numeric_rejects_invalid_prices(self):
        for value in (None, True, float("nan"), float("inf"), 0, -1, "not-a-price"):
            with self.subTest(value=value):
                self.assertIsNone(app.numeric(value))
        self.assertEqual(app.numeric("12.345", 2), 12.35)

    def test_html_embeds_compressed_fixture_without_placeholders(self):
        html = app.make_html(self.snapshot, {"items": {}}, inline=True)
        self.assertNotIn("CHART_DATA", html)
        self.assertNotIn("CHART_SCRIPT", html)
        match = re.search(r'data-market-payload><!--([^<]+)--></script>', html)
        if not match:
            match = re.search(r'data-market-payload>([^<]+)</script>', html)
        self.assertIsNotNone(match)
        payload = json.loads(gzip.decompress(base64.b64decode(match.group(1))))
        self.assertEqual(len(payload["metadata"]), len(app.SERIES))
        self.assertEqual(payload["series"]["SPX"][-1][1], self.snapshot["series"]["SPX"][-1][1])

    def test_local_http_routes_and_host_validation(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.MarketHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:" + str(server.server_port)

        def get(path, host=None):
            request = Request(base + path, headers={"Host": host} if host else {})
            try:
                with urlopen(request, timeout=3) as response:
                    return response.status, response.headers, response.read()
            except HTTPError as error:
                body = error.read()
                result = error.code, error.headers, body
                error.close()
                return result

        try:
            code, headers, body = get("/")
            self.assertEqual(code, 200)
            self.assertIn(b"global-market-returns", body)
            self.assertNotIn(b"CHART_DATA", body)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(headers.get("Cache-Control"), "no-store")

            self.assertEqual(get("/health")[0], 200)
            for route in ("/data.csv", "/summary.csv"):
                code, headers, body = get(route)
                self.assertEqual(code, 200)
                self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
                self.assertIn("attachment", headers.get("Content-Disposition", ""))
                self.assertGreater(len(list(csv.reader(body.decode("utf-8-sig").splitlines()))), 2)
            self.assertEqual(get("/missing")[0], 404)
            self.assertEqual(get("/health", "attacker.example")[0], 400)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
