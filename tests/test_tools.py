import csv
import gzip
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.error import HTTPError

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import dataflow_l2_mcp as service


QUERY = dict(symbol="600519.SH", start_date="2025-01-02", end_date="2025-01-02")
FAKE = "offline-test-value"
ALLOWED = {"LEVEL2_ALLOW_PAID": "1", "LEVEL2_API_KEY": FAKE}


class ToolTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.exports = self.root / "exports"
        self.enterContext(patch.dict(os.environ, {"LEVEL2_EXPORT_DIR": str(self.exports)}, clear=True))
        self.sdk = self.enterContext(patch.object(service, "Level2"))
        self.client = self.sdk.return_value
        self.client.sample_trades.return_value = [{"time": "093000000", "id": str(i)} for i in range(100)]
        self.path = self.root / "result.csv.gz"
        self.path.write_bytes(gzip.compress(b"time,price\n" + b"093000000,100\n" * 100))
        self.client.download.return_value = self.path

    async def test_free_summary_and_sample_without_key(self):
        self.client.sample.return_value = {"trade_rows": 123}
        self.assertEqual(await service.call_tool("sample_summary", {"days": 23}), {"trade_rows": 123})
        self.client.sample.assert_called_once_with(23)
        result = await service.call_tool("sample_trades", {})
        self.assertEqual(result["row_count"], 100)
        self.assertEqual(len(result["preview"]), 5)
        self.assertTrue(result["truncated"])
        self.assertFalse(self.exports.exists())
        self.client.download.assert_not_called()

    async def test_free_export_is_complete_and_unique(self):
        args = {"limit": 0, "export_csv": True}
        first = await service.call_tool("sample_trades", args)
        second = await service.call_tool("sample_trades", args)
        self.assertNotEqual(first["export_file"], second["export_file"])
        self.assertEqual(first["preview"], [])
        with (self.exports / first["export_file"]).open(encoding="utf-8", newline="") as file:
            self.assertEqual(list(csv.DictReader(file)), self.client.sample_trades.return_value)
        self.client.download.assert_not_called()

    async def test_both_history_tools_require_separate_opt_in_and_confirmation(self):
        for name in ("query_history", "export_history"):
            for env, args in [
                ({}, {}),
                ({"LEVEL2_API_KEY": FAKE}, {"confirm_paid": True}),
                ({"LEVEL2_ALLOW_PAID": "1"}, {"confirm_paid": True}),
                ({**ALLOWED, "LEVEL2_ALLOW_PAID": "true"}, {"confirm_paid": True}),
                (ALLOWED, {}),
                (ALLOWED, {"confirm_paid": False}),
                (ALLOWED, {"confirm_paid": "true"}),
                (ALLOWED, {"confirm_paid": 1}),
            ]:
                with patch.dict(os.environ, env):
                    result = await service.call_tool(name, {**QUERY, **args})
                    self.assertTrue(result.isError)
                    self.assertNotIn(FAKE, str(result))
        self.sdk.assert_not_called()
        self.assertFalse(self.exports.exists())

    async def test_parameters_rejected_before_download(self):
        os.environ.update(ALLOWED)
        for invalid in [
            {"api_key": FAKE}, {"path": "/example"}, {"edge_origin": "https://example.org"},
            {"limit": 21}, {"limit": -1}, {"limit": False}, {"symbol": "invalid"},
            {"start_date": "2025-02-29"}, {"end_date": "2025-01-01"}, {"channel": "invalid"},
            {"start_time": "25:00:00"}, {"start_time": "15:00:00", "end_time": "10:00:00"},
            {"fields": ["time", "time"]}, {"fields": []},
        ]:
            result = await service.call_tool("export_history", {**QUERY, "confirm_paid": True, **invalid})
            self.assertTrue(result.isError)
            self.assertNotIn(FAKE, str(result))
        for name, args in [("sample_summary", {"days": 2}), ("sample_summary", {"days": True}),
                           ("sample_trades", {"limit": 101}), ("sample_trades", {"api_key": FAKE})]:
            self.assertTrue((await service.call_tool(name, args)).isError)
        self.sdk.assert_not_called()

    async def test_history_forwards_only_query_and_does_not_remember_consent(self):
        os.environ.update(ALLOWED)
        params = dict(**QUERY, fields=["time", "price"], channel="trades",
                      start_time="09:30:00", end_time="09:30:59.999")
        result = await service.call_tool("query_history", dict(**params, confirm_paid=True, limit=20))
        self.assertEqual(len(result["preview"]), 20)
        self.assertEqual(result["row_count"], 100)
        self.assertEqual(result["preview"][0]["time"], "093000000")
        self.assertNotIn("export_file", result)
        self.assertFalse(self.exports.exists())
        self.assertTrue((await service.call_tool("query_history", params)).isError)
        self.client.download.assert_called_once_with(**params)
        self.sdk.assert_called_once_with()

    async def test_export_full_history_not_just_preview(self):
        os.environ.update(ALLOWED)
        result = await service.call_tool("export_history", dict(**QUERY, confirm_paid=True, limit=1))
        self.assertEqual(result["row_count"], 100)
        self.assertEqual(len(result["preview"]), 1)
        self.assertEqual(result["compressed_bytes"], self.path.stat().st_size)
        name = result["export_file"]
        self.assertTrue(name.endswith(".csv.gz"))
        self.assertEqual(Path(name).name, name)
        self.assertEqual((self.exports / name).read_bytes(), self.path.read_bytes())
        self.assertNotIn(str(self.root), json.dumps(result))

    async def test_empty_history_creates_no_file(self):
        os.environ.update(ALLOWED)
        self.client.download.return_value = None
        result = await service.call_tool("export_history", dict(**QUERY, confirm_paid=True))
        self.assertEqual(result["row_count"], 0)
        self.assertNotIn("export_file", result)
        self.assertFalse(self.exports.exists())

    async def test_no_key_or_raw_exception_in_results(self):
        os.environ.update(ALLOWED)
        self.client.download.side_effect = [RuntimeError(FAKE), service.Level2Error(FAKE, 403)]
        for _ in range(2):
            result = await service.call_tool("query_history", dict(**QUERY, confirm_paid=True))
            self.assertTrue(result.isError)
            self.assertNotIn(FAKE, str(result))
        self.client.sample_trades.side_effect = HTTPError("https://example.org", 404, FAKE, {}, None)
        error = await service.call_tool("sample_trades", {})
        self.assertIn("404", str(error))
        self.assertNotIn(FAKE, str(error))
        self.client.sample.return_value = {"extra": FAKE}
        self.assertNotIn(FAKE, str(await service.call_tool("sample_summary", {})))

    async def test_preview_byte_limit(self):
        self.client.sample_trades.return_value = [{"text": "字" * 20000}]
        result = await service.call_tool("sample_trades", {})
        self.assertEqual(result["preview"], [])
        self.assertTrue(result["truncated"])


class StdioTests(IsolatedAsyncioTestCase):
    async def test_official_client_stdio_round_trip(self):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "dataflow_l2_mcp"],
            env={"LEVEL2_ALLOW_PAID": "0", "LEVEL2_API_KEY": ""},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            self.assertEqual({t.name for t in tools},
                             {"sample_summary", "sample_trades", "query_history", "export_history"})
            for tool in tools:
                self.assertFalse(tool.inputSchema["additionalProperties"])
                self.assertNotIn("api_key", json.dumps(tool.inputSchema).lower())
            result = await client.call_tool("query_history", dict(**QUERY, confirm_paid=True))
            self.assertTrue(result.isError)
            self.assertIn("默认关闭", result.content[0].text)
            invalid = await client.call_tool("sample_trades", {"api_key": FAKE})
            self.assertTrue(invalid.isError)
            self.assertNotIn(FAKE, str(invalid))
