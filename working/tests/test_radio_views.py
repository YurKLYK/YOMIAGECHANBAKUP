import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from src.radio_views import (
    RadioPanel,
    RadioSettingsPanel,
    RadioOwnerSettingsPanel,
    PlaylistRadioActionsView,
    PlaylistRadioDeleteView,
    PlaylistRadioManageView,
    PlaylistRadioURLModal,
)


def test_radio_operations_and_settings_are_separate():
    manager = Mock()
    operations = {item.label for item in RadioPanel(manager).children}
    settings = {item.label for item in RadioSettingsPanel(manager).children}
    owner_settings = {item.label for item in RadioOwnerSettingsPanel(manager).children}
    assert operations == {"放送を開始", "放送を停止", "ラジオから退出", "ラジオを探して聞く"}
    assert "音楽ラジオ局" in settings
    assert operations.isdisjoint(settings)
    assert owner_settings == {"音楽ラジオ局", "ラジオ局を削除"}


class PlaylistRadioViewsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row = dict(id=1, owner_id=99, guild_id=10, name="Test", playlist_url="https://youtu.be/old")
        self.manager = Mock()
        self.manager.database.list_playlist_radios.return_value = [self.row]
        self.manager.update_playlist_radio_url = AsyncMock()
        self.manager.delete_station_forum_threads = AsyncMock()
        self.interaction = SimpleNamespace(
            user=SimpleNamespace(id=99), guild=None, data={"values": ["1"]},
            response=SimpleNamespace(
                send_message=AsyncMock(), send_modal=AsyncMock(),
                edit_message=AsyncMock(), defer=AsyncMock(),
            ),
            edit_original_response=AsyncMock(),
        )

    async def test_manage_select_opens_replace_and_delete_controls(self):
        view = PlaylistRadioManageView(self.manager, 99)
        await view.selected(self.interaction)
        actions = self.interaction.response.edit_message.call_args.kwargs["view"]
        self.assertIsInstance(actions, PlaylistRadioActionsView)
        self.assertEqual(
            {item.label for item in actions.children},
            {"リンクを変更", "局を削除", "局名・説明を変更", "スレッドを削除"},
        )
        await actions.replace.callback(self.interaction)
        modal = self.interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal, PlaylistRadioURLModal)
        self.assertEqual(modal.url.default, self.row["playlist_url"])
        await actions.confirm_delete.callback(self.interaction)
        self.assertIsInstance(
            self.interaction.response.edit_message.call_args.kwargs["view"], PlaylistRadioDeleteView
        )

    async def test_modal_rechecks_owner_before_update(self):
        modal = PlaylistRadioURLModal(self.manager, 99, self.row)
        self.interaction.user.id = 100
        await modal.on_submit(self.interaction)
        self.manager.update_playlist_radio_url.assert_not_awaited()
        self.interaction.response.send_message.assert_awaited_once()

    async def test_delete_uses_saved_home_server_even_outside_guild(self):
        view = PlaylistRadioDeleteView(self.manager, 99, 1, "Test")
        await view.delete.callback(self.interaction)
        self.manager.delete_station_forum_threads.assert_awaited_once_with(10, 99, "playlist:1")

    async def test_other_user_cannot_operate_actions(self):
        view = PlaylistRadioActionsView(self.manager, 99, self.row)
        self.interaction.user.id = 100
        self.assertFalse(await view.interaction_check(self.interaction))


class RadioMenuEntryTest(unittest.IsolatedAsyncioTestCase):
    def interaction(self, *, admin=True, in_voice=True):
        return SimpleNamespace(
            guild=SimpleNamespace(id=1),
            user=SimpleNamespace(
                id=99, guild_permissions=SimpleNamespace(administrator=admin),
                voice=SimpleNamespace(channel=object()) if in_voice else None,
            ),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )

    async def test_start_opens_private_consent_and_does_not_start_broadcast(self):
        from src.radio_views import open_radio_start, BroadcastConsentView
        manager = Mock()
        interaction = self.interaction()
        await open_radio_start(manager, interaction)
        response = interaction.response.send_message.call_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertIsInstance(response["view"], BroadcastConsentView)
        manager.start.assert_not_called()
        interaction.response.edit_message.assert_not_awaited()

    async def test_start_requires_admin_and_voice(self):
        from src.radio_views import open_radio_start
        for interaction in (self.interaction(admin=False), self.interaction(in_voice=False)):
            await open_radio_start(Mock(), interaction)
            self.assertNotIn("view", interaction.response.send_message.call_args.kwargs)

    async def test_listen_opens_private_station_picker(self):
        from src.radio_views import open_radio_listen, RadioStationSelectView
        manager = Mock()
        manager.active_stations.return_value = [SimpleNamespace(
            guild_id=1, name="Test", description="", genre="音楽", listeners=set(), quality_mode="radio"
        )]
        manager.listener_count.return_value = 0
        interaction = self.interaction(admin=False)
        await open_radio_listen(manager, interaction)
        response = interaction.response.send_message.call_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertIsInstance(response["view"], RadioStationSelectView)
        interaction.response.edit_message.assert_not_awaited()

    async def test_listen_explains_when_no_stations_are_available(self):
        from src.radio_views import open_radio_listen
        manager = Mock()
        manager.active_stations.return_value = []
        interaction = self.interaction()
        await open_radio_listen(manager, interaction)
        self.assertIn("現在放送中", interaction.response.send_message.call_args.args[0])


class BrokenRadioViewsTest(unittest.IsolatedAsyncioTestCase):
    async def test_station_picker_paginates_after_excluding_broken_links(self):
        from src.radio_views import RadioStationSelectView, station_embed
        broken = [SimpleNamespace(
            guild_id=-(index + 1), name=f"Broken {index}", link_broken=True,
            current_track="", genre="音楽", description="", listeners=set(), quality_mode="radio",
        ) for index in range(25)]
        good = SimpleNamespace(
            guild_id=123, name="Available", link_broken=False,
            current_track="", genre="音楽", description="", listeners=set(), quality_mode="radio",
        )
        manager = Mock()
        manager.active_stations.return_value = broken + [good]
        manager.listener_count.return_value = 0
        view = RadioStationSelectView(manager, 99)
        select = next(item for item in view.children if hasattr(item, "options"))
        self.assertEqual([option.value for option in select.options], ["123"])
        self.assertTrue(view.next.disabled)
        self.assertEqual(station_embed(manager, include_broken=False).fields[0].name, "Available")

    async def test_broken_station_is_labeled_but_not_selectable(self):
        from src.radio_views import station_embed, RadioStationSelectView
        broken = SimpleNamespace(
            guild_id=-1000001, name="Broken", link_broken=True, current_track="Old song",
            genre="音楽", description="", listeners=set(), quality_mode="radio",
        )
        good = SimpleNamespace(
            guild_id=-1000002, name="Good", link_broken=False, current_track="Good song",
            genre="音楽", description="", listeners=set(), quality_mode="radio",
        )
        manager = Mock()
        manager.active_stations.return_value = [broken, good]
        manager.listener_count.return_value = 0
        embed = station_embed(manager)
        self.assertIn("リンク切れ中", embed.fields[0].name)
        self.assertNotIn("再生中", embed.fields[0].value)
        view = RadioStationSelectView(manager, 99)
        select = next(item for item in view.children if hasattr(item, "options"))
        self.assertEqual([o.value for o in select.options], [str(good.guild_id)])
        manager.active_stations.return_value = [broken]
        view = RadioStationSelectView(manager, 99)
        select = next(item for item in view.children if hasattr(item, "options"))
        self.assertTrue(select.disabled)
