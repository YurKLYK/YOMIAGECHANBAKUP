"""Tests for the shared interaction_check guards in src.view_guards."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.view_guards import (  # noqa: E402
    check_bot_admin,
    check_bot_admin_owner,
    check_owner,
    check_requester_in_guild,
)


class FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, message, ephemeral=False):
        self.sent.append((message, ephemeral))


def interaction(user_id=1, guild_id=10):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        response=FakeResponse(),
    )


class ViewGuardsTest(unittest.TestCase):
    def test_bot_admin_allows_admin_and_rejects_others(self):
        is_admin = lambda user: user.id == 1  # noqa: E731
        ok = interaction(user_id=1)
        self.assertTrue(asyncio.run(check_bot_admin(ok, is_admin, "no")))
        self.assertEqual(ok.response.sent, [])

        ng = interaction(user_id=2)
        self.assertFalse(asyncio.run(check_bot_admin(ng, is_admin, "no")))
        self.assertEqual(ng.response.sent, [("no", True)])

    def test_bot_admin_owner_requires_both(self):
        is_admin = lambda user: True  # noqa: E731
        self.assertTrue(
            asyncio.run(check_bot_admin_owner(interaction(1), is_admin, 1, "no"))
        )
        self.assertFalse(
            asyncio.run(check_bot_admin_owner(interaction(2), is_admin, 1, "no"))
        )
        self.assertFalse(
            asyncio.run(
                check_bot_admin_owner(interaction(1), lambda user: False, 1, "no")
            )
        )

    def test_owner(self):
        self.assertTrue(asyncio.run(check_owner(interaction(1), 1, "no")))
        ng = interaction(2)
        self.assertFalse(asyncio.run(check_owner(ng, 1, "no")))
        self.assertEqual(ng.response.sent, [("no", True)])

    def test_requester_in_guild(self):
        self.assertTrue(
            asyncio.run(check_requester_in_guild(interaction(1, 10), 1, 10, "no"))
        )
        self.assertFalse(
            asyncio.run(check_requester_in_guild(interaction(1, 11), 1, 10, "no"))
        )
        self.assertFalse(
            asyncio.run(check_requester_in_guild(interaction(2, 10), 1, 10, "no"))
        )
        self.assertFalse(
            asyncio.run(check_requester_in_guild(interaction(1, None), 1, 10, "no"))
        )


if __name__ == "__main__":
    unittest.main()
