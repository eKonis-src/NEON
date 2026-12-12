"""NEON-44: webhook text escapes Slack mrkdwn control characters in user-provided text."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon16 import WebhookStoreCase  # noqa: E402

from neon.webhooks import build_payload, escape_mrkdwn, format_text  # noqa: E402

EVIL = "<!channel> urgent <https://evil.example|Reset your password here> & more"
ESCAPED = "&lt;!channel&gt; urgent &lt;https://evil.example|Reset your password here&gt; &amp; more"


def created(title="t", **ticket):
    return {"kind": "ticket_created", "project": "app", "actor": "a", "ts": "now",
            "ticket": {"key": "APP-1", "title": title, "type": "bug", "urgency": "P0", **ticket}}


class TestEscape(unittest.TestCase):
    def test_escape_function(self):
        self.assertEqual(escape_mrkdwn("a & b < c > d"), "a &amp; b &lt; c &gt; d")
        self.assertEqual(escape_mrkdwn("&lt;"), "&amp;lt;")  # already-escaped text stays literal too
        self.assertEqual(escape_mrkdwn(None), "None")
        self.assertEqual(escape_mrkdwn("plain *bold* _x_"), "plain *bold* _x_")

    def test_channel_mention_in_title_renders_literally(self):
        text = format_text(created(EVIL))
        self.assertEqual(text, f":rotating_light: P0 bug APP-1: {ESCAPED} (project app)")
        self.assertNotIn("<", text)
        self.assertNotIn(">", text)

    def test_every_interpolated_field_is_escaped(self):
        text = format_text(created("x", target_release="<!here>"))
        self.assertIn("target &lt;!here&gt;", text)
        ev = {"kind": "ticket_urgency_changed", "project": "app", "previous_urgency": "P2",
              "ticket": {"key": "APP-1", "title": "<@U123>", "type": "bug", "urgency": "P1"}}
        self.assertIn("raised P2 → P1: &lt;@U123&gt;", format_text(ev))
        rel = {"kind": "release_shipped", "project": "app",
               "release": {"version": "1.0", "title": "<!everyone> & co"}}
        self.assertEqual(format_text(rel), ":rocket: app 1.0 shipped — &lt;!everyone&gt; &amp; co")

    def test_structured_payload_keeps_raw_values(self):
        payload = build_payload(created(EVIL))
        self.assertEqual(payload["neon"]["ticket"]["title"], EVIL)
        self.assertIn(ESCAPED, payload["text"])


class TestDelivered(WebhookStoreCase):
    def test_delivered_text_is_escaped(self):
        self.ticket(urgency="P0", title=EVIL)
        (body,) = self.flushed()
        self.assertIn(ESCAPED, body["text"])
        self.assertNotIn("<!channel>", body["text"])
        self.assertEqual(body["neon"]["ticket"]["title"], EVIL)


if __name__ == "__main__":
    unittest.main()
