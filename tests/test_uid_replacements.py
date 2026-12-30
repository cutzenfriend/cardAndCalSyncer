import itertools
import tempfile
import unittest
from pathlib import Path

from test_contact_guard import card, MemoryStorage, SqliteStatus, sync, protect


class ReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def scenario(self, case):
        for reverse, winner in itertools.product((False, True), ("a wins", "b wins")):
            with self.subTest(reverse=reverse, winner=winner), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                local, remote = MemoryStorage(), MemoryStorage()
                sides = (remote, local) if reverse else (local, remote)

                async def run():
                    status = SqliteStatus(str(root / "status"))
                    try:
                        with protect(root / "guard.json") as held:
                            await sync(*sides, status, conflict_resolution=winner)
                        return held
                    finally:
                        status.close()

                async def unchanged():
                    before = [dict(s.items) for s in sides]
                    held = await run()
                    self.assertEqual([s.items for s in sides], before)
                    self.assertTrue(held)

                await local.upload(card("a"))
                await run()
                await case(local, remote, run, unchanged)

    async def test_conflict_collision(self):
        async def case(local, remote, run, unchanged):
            await local.upload(card("g", "Other"))
            await remote.update("a", card("g"), remote.items["a"][0])
            await unchanged()
            await unchanged()
        await self.scenario(case)
    async def test_follow_up_changes_both_sides(self):
        async def case(local, remote, run, unchanged):
            remote.items.clear()
            await remote.upload(card("g"))
            await unchanged()
            await remote.update("g", card("h", "Changed"), remote.items["g"][0])
            await unchanged()
            await local.update("a", card("next"), local.items["a"][0])
            await unchanged()
            remote.items.clear()
            await remote.upload(card("third", "Changed"))
            await unchanged()
        await self.scenario(case)
    async def test_changed_uid_after_update(self):
        await self.after_update(False)

    async def test_changed_uid_after_etag_refresh(self):
        await self.after_update(True)

    async def after_update(self, refresh):
        async def case(local, remote, run, unchanged):
            await local.update("a", card("a", "New"), local.items["a"][0])
            self.assertFalse(await run())
            self.assertIn("FN:New", remote.items["a"][1].raw)
            if refresh:
                await local.update("a", card("a", "New"), local.items["a"][0])
            remote.items.clear()
            await remote.upload(card("g", "New"))
            await unchanged()
            await unchanged()
        await self.scenario(case)
    async def test_update_collision(self):
        async def case(local, remote, run, unchanged):
            await local.upload(card("g", "Other"))
            await run()
            remote.items.pop("g")
            await remote.update("a", card("g", "Rekeyed"), remote.items["a"][0])
            await unchanged()
            await unchanged()
        await self.scenario(case)

    async def test_known_uid_at_new_url(self):
        await self.known_uid_case(False)

    async def test_known_uid_after_quarantine(self):
        await self.known_uid_case(True)

    async def known_uid_case(self, quarantine_first):
        async def case(local, remote, run, unchanged):
            await local.upload(card("x", "Other"))
            await run()
            if quarantine_first:
                remote.items.pop("a")
                await remote.upload(card("g"))
                await unchanged()
            remote.items.clear()
            remote.items["moved"] = ("next-version", card("x"))
            await unchanged()
            await unchanged()
        await self.scenario(case)

    async def test_resource_keys_are_provider_local(self):
        async def case(local, remote, run, unchanged):
            remote.items.clear()
            await remote.upload(card("g"))
            await unchanged()
            # Same path as the held remote resource, different local card.
            local.items["g"] = ("test-etag", card("friend", "Friend"))
            await run()
            self.assertIn("friend", remote.items)
            self.assertEqual(remote.items["g"][1].uid, "g")
            await unchanged()
        await self.scenario(case)
