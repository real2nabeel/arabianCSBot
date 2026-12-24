import json
import os
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from cogs import staff_reports as sr


class EmbedTests(TestCase):
    def test_limits(self):
        e = sr.build_embed({"title": "t" * 500, "text": "x" * 5000, "fields": [{"name": "n", "value": "v" * 3000}] * 40})
        self.assertLessEqual(len(e), 6000)
        self.assertIn("Cut short", e.footer.text)

    def test_empty_report(self):
        self.assertEqual(sr.build_embed({}).title, "Report")


class PostTests(IsolatedAsyncioTestCase):
    async def run_with(self, files, public=False):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                with open(os.path.join(d, name), "w", encoding="utf8") as f:
                    f.write(text)
            channel = SimpleNamespace(send=AsyncMock(), guild=SimpleNamespace(default_role=object()),
                                      permissions_for=lambda role: SimpleNamespace(view_channel=public))
            cog = sr.StaffReports(SimpleNamespace(get_channel=Mock(return_value=channel)))
            with patch.object(sr, "STAFF_REPORTS_DIR", d), patch.object(sr, "STAFF_REPORTS_CHANNEL_ID", 1):
                await cog.post_waiting()
                await cog.post_waiting()   # nothing may be posted twice
            found = sorted(os.path.relpath(os.path.join(r, f), d).replace(os.sep, "/") for r, _, F in os.walk(d) for f in F)
            return [c.kwargs["embed"].title for c in channel.send.await_args_list], found

    async def test_posts_once_oldest_first_and_survives_a_bad_file(self):
        titles, found = await self.run_with({"b.json": json.dumps({"title": "B"}), "a.json": json.dumps({"title": "A"}),
                                             "0.json": "{broken", "c.json.part": "{}"})
        self.assertEqual(titles, ["A", "B"])
        self.assertEqual(found, ["0.json.bad", "c.json.part", "posted/a.json", "posted/b.json"])

    async def test_public_channel_is_refused(self):
        titles, found = await self.run_with({"a.json": json.dumps({"title": "A"})}, public=True)
        self.assertEqual((titles, found), ([], ["a.json"]))
