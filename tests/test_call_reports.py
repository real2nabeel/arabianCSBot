from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs import call_reports as cr

NOW = datetime(2026, 12, 25, 20, 0, 0)


def report(**changes):
    row = {"id": 7, "created_at": NOW, "updated_at": NOW, "map_name": "de_dust2", "target_auth": "STEAM_0:1:5",
           "target_name": "Bad_Guy", "target_key": "STEAM_0:1:5", "admins_online": 0, "reporters": 1, "status": "open",
           "staff_name": "", "staff_via": "", "rev": 1}
    return {**row, **changes}


ENTRY = {"reporter_auth": "STEAM_0:0:1", "reporter_name": "@everyone *x*", "reason": "wall\nhack `now`"}
HISTORY = {"hours": 12, "bans": 2, "last_ban": "Cheating", "earlier": 1}


class RuleTests(TestCase):
    def ping(self, minutes=0, **changes):
        return cr.needs_ping(report(**changes), (NOW + timedelta(minutes=minutes)).replace(tzinfo=timezone.utc))

    def test_ping_only_when_needed(self):
        self.assertTrue(self.ping())
        self.assertFalse(self.ping(admins_online=1))
        self.assertTrue(self.ping(admins_online=1, reporters=2))
        self.assertFalse(self.ping(status="taken"))
        self.assertFalse(self.ping(minutes=20))

    def test_steam_profile(self):
        self.assertEqual(cr.steam_profile("STEAM_0:1:5"), "https://steamcommunity.com/profiles/76561197960265739")
        self.assertIsNone(cr.steam_profile("VALVE_0:1:5"))

    def test_embed(self):
        embed = cr.build_embed(report(status="handled", staff_name="Adm", staff_via="discord"), [ENTRY] * 9, HISTORY)
        fields = {f.name: f.value for f in embed.fields}
        self.assertNotIn("@everyone", fields["Reported for"])
        self.assertIn("\\*x\\*", fields["Reported for"])
        self.assertIn("and 3 more", fields["Reported for"])
        self.assertEqual(fields["Status"], "Handled by Adm on Discord")
        self.assertIn("Earlier bans: 2 (last: Cheating)", fields["History"])
        self.assertLessEqual(len(embed), 6000)
        hidden = cr.build_embed(report(), [], {"hours": None, "bans": None, "last_ban": None, "earlier": 0})
        self.assertEqual({f.name: f.value for f in hidden.fields}["History"], "Earlier reports: 0")


class CogTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = SimpleNamespace(id=55, edit=AsyncMock(), reply=AsyncMock())
        self.public = False
        self.channel = SimpleNamespace(
            send=AsyncMock(return_value=self.message), get_partial_message=Mock(return_value=self.message),
            guild=SimpleNamespace(default_role=object()),
            permissions_for=lambda role: SimpleNamespace(view_channel=self.public))
        self.rows = [report()]
        self.set_result = {"changed": 1, "status": "handled", "staff_name": "Adm"}

        async def fetch_all(query, args=None):
            return self.rows if "FROM call_reports " in query else [ENTRY] if "entries" in query else []

        async def fetch_one(query, args=None):
            return self.set_result if query.startswith("CALL") else {"n": 0}
        self.players = SimpleNamespace(fetch_all=AsyncMock(side_effect=fetch_all), fetch_one=AsyncMock(side_effect=fetch_one))
        self.bot = SimpleNamespace(
            get_channel=Mock(return_value=self.channel), db_players=self.players,
            db_history=SimpleNamespace(fetch_one=AsyncMock(return_value={"seconds": 7300})),
            db_bot=SimpleNamespace(execute=AsyncMock()))
        self.cog = cr.CallReports(self.bot)
        for name, value in {"CALL_REPORTS_CHANNEL_ID": 1, "CALL_REPORTS_PING_ROLE_ID": 9, "CALL_REPORTS_STAFF_ROLE_IDS": set()}.items():
            p = patch.object(cr, name, value); p.start(); self.addCleanup(p.stop)
        p = patch.object(cr.discord.utils, "utcnow", return_value=NOW.replace(tzinfo=timezone.utc)); p.start(); self.addCleanup(p.stop)

    async def test_posts_once_and_pings(self):
        await self.cog.post_changes()
        await self.cog.post_changes()
        self.channel.send.assert_awaited_once()
        self.assertIn("<@&9>", self.channel.send.await_args.kwargs["content"])
        self.assertEqual(len(self.channel.send.await_args.kwargs["view"].children), 2)
        self.message.edit.assert_not_awaited()

    async def test_second_reporter_pings_with_a_reply_once(self):
        self.rows = [report(admins_online=1)]
        await self.cog.post_changes()
        self.assertIsNone(self.channel.send.await_args.kwargs["content"])
        self.rows = [report(admins_online=1, reporters=2, rev=2)]
        await self.cog.post_changes()
        self.rows = [report(admins_online=1, reporters=3, rev=3)]
        await self.cog.post_changes()
        self.assertEqual(self.message.edit.await_count, 2)
        self.message.reply.assert_awaited_once()

    async def test_closed_report_loses_its_buttons(self):
        await self.cog.post_changes()
        self.rows = [report(status="false", staff_name="A", staff_via="game", rev=2)]
        await self.cog.post_changes()
        self.assertIsNone(self.message.edit.await_args.kwargs["view"])

    async def test_report_taken_in_game_can_still_be_closed(self):
        self.rows = [report(status="taken", staff_name="A", staff_via="game")]
        await self.cog.post_changes()
        labels = [b.item.label for b in self.channel.send.await_args.kwargs["view"].children]
        self.assertEqual(labels, ["Handled", "False report"])

    async def test_public_channel_is_refused(self):
        self.public = True
        with self.assertRaises(RuntimeError):
            await self.cog.post_changes()
        self.channel.send.assert_not_awaited()

    async def test_deleted_message_is_left_alone(self):
        await self.cog.post_changes()
        self.message.edit.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        self.rows = [report(rev=2)]
        await self.cog.post_changes()
        await self.cog.post_changes()
        self.assertEqual(self.message.edit.await_count, 1)

    def interaction(self, role):
        return SimpleNamespace(
            user=SimpleNamespace(roles=[SimpleNamespace(id=role)], display_name="Ad\nm" + "x" * 40, name="adm"),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))

    def calls(self):
        return [c.args[1] for c in self.players.fetch_one.await_args_list if c.args[0].startswith("CALL")]

    async def test_buttons_are_for_staff_only(self):
        press = self.interaction(role=3)
        await self.cog.press(press, 7, "handled")
        press.response.send_message.assert_awaited_once()
        self.assertEqual(self.calls(), [])

    async def test_button_changes_the_report(self):
        press = self.interaction(role=9)
        await self.cog.press(press, 7, "handled")
        report_id, status, staff = self.calls()[0]
        self.assertEqual((report_id, status, staff[:3], len(staff)), (7, "handled", "Adm", 31))
        press.followup.send.assert_not_awaited()

    async def test_button_too_late(self):
        self.set_result = {"changed": 0, "status": "handled", "staff_name": "Other"}
        press = self.interaction(role=9)
        await self.cog.press(press, 7, "handled")
        self.assertIn("Handled already by Other", press.followup.send.await_args.args[0])
