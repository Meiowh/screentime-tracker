"""The open/close endpoints must accept app names with spaces / non-ASCII (URL encoded)."""

import unittest
from unittest import mock

try:
    from starlette.testclient import TestClient
    from src.app import mcp
    HAVE_APP = True
except Exception:  # psycopg2 / mcp / httpx not installed in a minimal test env
    HAVE_APP = False


@unittest.skipUnless(HAVE_APP, "app dependencies not installed")
class OpenCloseRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(mcp.streamable_http_app())

    def _hit(self, path):
        with mock.patch("src.db.insert_event", return_value={"id": 1, "ts": "2026-12-05"}) as ins:
            r = self.client.get(path)
        return r, ins

    def test_space_encoded_as_percent20(self):
        r, ins = self._hit("/api/screentime/open/Grok%20Bot")
        self.assertEqual(r.status_code, 200)
        # Event payload keeps the original name; response also names the alias target.
        ins.assert_called_once_with("app_open", value="Grok Bot")
        self.assertEqual(r.json()["app"], "Grok Bot")
        self.assertEqual(r.json()["canonical_app"], "恋爱中")

    def test_chinese_name_percent_encoded(self):
        r, ins = self._hit("/api/screentime/close/%E5%B0%8F%E7%BA%A2%E4%B9%A6")
        self.assertEqual(r.status_code, 200)
        ins.assert_called_once_with("app_close", value="小红书")

    def test_plain_name(self):
        r, ins = self._hit("/api/screentime/open/GrokBot")
        self.assertEqual(r.json()["app"], "GrokBot")

    def test_blank_name_rejected(self):
        r, ins = self._hit("/api/screentime/open/%20")
        self.assertEqual(r.status_code, 400)
        ins.assert_not_called()


if __name__ == "__main__":
    unittest.main()
