import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.admin_views import create_congestion_view
from src.congestion_policy import DEFAULT_POLICY


def button(view, label):
    return next(item for item in view.children if item.label == label)


def interaction(user_id):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), response=SimpleNamespace(send_message=AsyncMock()))


def test_queue_switch_requires_admin_and_confirms_revision():
    async def scenario():
        record = {"revision": 3, "policy": copy.deepcopy(DEFAULT_POLICY)}
        get_policy = AsyncMock(return_value=record)
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, get_policy, set_policy, AsyncMock(),
        )
        outsider = interaction(999)
        assert await view.interaction_check(outsider) is False
        assert not get_policy.await_count

        admin = interaction(123)
        assert await view.interaction_check(admin) is True
        await button(view, "待機列オン・オフ").callback(admin)
        confirm_view = admin.response.send_message.await_args.kwargs["view"]
        assert await confirm_view.interaction_check(outsider) is False
        assert await confirm_view.interaction_check(admin) is True
        await button(confirm_view, "変更を確定").callback(admin)
        set_policy.assert_awaited_once()
        policy, revision, actor_id = set_policy.await_args.args
        assert policy["queue_enabled"] is True
        assert revision == 3 and actor_id == 123
        assert record["policy"]["queue_enabled"] is False

    asyncio.run(scenario())


def test_stale_queue_panel_does_not_overwrite_newer_setting():
    async def scenario():
        record = {"revision": 3, "policy": copy.deepcopy(DEFAULT_POLICY)}
        get_policy = AsyncMock(return_value={"revision": 4, "policy": copy.deepcopy(DEFAULT_POLICY)})
        set_policy = AsyncMock()
        admin = interaction(123)
        view = create_congestion_view(
            lambda user: user.id == 123, record, get_policy, set_policy, AsyncMock(),
        )
        await button(view, "待機列オン・オフ").callback(admin)
        confirm_view = admin.response.send_message.await_args.kwargs["view"]
        await button(confirm_view, "変更を確定").callback(admin)
        set_policy.assert_not_awaited()
        assert "開き直してください" in admin.response.send_message.await_args.args[0]

    asyncio.run(scenario())


def test_mode_select_changes_only_monitoring_mode_after_confirmation():
    async def scenario():
        record = {"revision": 3, "policy": copy.deepcopy(DEFAULT_POLICY)}
        get_policy = AsyncMock(return_value=record)
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, get_policy, set_policy, AsyncMock(),
        )
        select = next(item for item in view.children if hasattr(item, "options"))
        assert [option.value for option in select.options] == ["OFF", "MONITOR", "DRY_RUN"]
        select._values = ["MONITOR"]
        admin = interaction(123)
        await select.callback(admin)
        confirm_view = admin.response.send_message.await_args.kwargs["view"]
        assert await confirm_view.interaction_check(interaction(999)) is False
        await button(confirm_view, "変更を確定").callback(admin)
        policy, revision, actor_id = set_policy.await_args.args
        assert policy["mode"] == "MONITOR"
        assert revision == 3 and actor_id == 123
        assert record["policy"]["mode"] == "OFF"

    asyncio.run(scenario())


def test_stale_mode_panel_cannot_overwrite_newer_setting():
    async def scenario():
        record = {"revision": 3, "policy": copy.deepcopy(DEFAULT_POLICY)}
        get_policy = AsyncMock(return_value={"revision": 4, "policy": copy.deepcopy(DEFAULT_POLICY)})
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, get_policy, set_policy, AsyncMock(),
        )
        select = next(item for item in view.children if hasattr(item, "options"))
        select._values = ["MONITOR"]
        admin = interaction(123)
        await select.callback(admin)
        confirm_view = admin.response.send_message.await_args.kwargs["view"]
        await button(confirm_view, "変更を確定").callback(admin)
        set_policy.assert_not_awaited()
        assert "開き直してください" in admin.response.send_message.await_args.args[0]

    asyncio.run(scenario())


def test_emergency_stop_requires_admin_and_turns_mode_off():
    async def scenario():
        record = {"revision": 4, "policy": copy.deepcopy(DEFAULT_POLICY)}
        record["policy"]["mode"] = "MONITOR"
        get_policy = AsyncMock(return_value=record)
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, get_policy, set_policy, AsyncMock(),
        )
        admin = interaction(123)
        await button(view, "緊急停止").callback(admin)
        confirm = admin.response.send_message.await_args.kwargs["view"]
        assert await confirm.interaction_check(interaction(999)) is False
        await button(confirm, "緊急停止を確定").callback(admin)
        policy, revision, actor = set_policy.await_args.args
        assert policy["mode"] == "OFF" and policy["emergency_stop"] is True
        assert revision == 4 and actor == 123
        assert record["policy"]["mode"] == "MONITOR"

    asyncio.run(scenario())


def test_emergency_resume_keeps_mode_off():
    async def scenario():
        record = {"revision": 5, "policy": copy.deepcopy(DEFAULT_POLICY)}
        record["policy"]["emergency_stop"] = True
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, AsyncMock(return_value=record),
            set_policy, AsyncMock(),
        )
        admin = interaction(123)
        await button(view, "緊急停止解除").callback(admin)
        confirm = admin.response.send_message.await_args.kwargs["view"]
        await button(confirm, "停止状態を解除").callback(admin)
        policy, revision, actor = set_policy.await_args.args
        assert policy["mode"] == "OFF" and policy["emergency_stop"] is False
        assert revision == 5 and actor == 123

    asyncio.run(scenario())


def test_time_limit_setting_uses_revisioned_confirmation():
    async def scenario():
        record = {"revision": 7, "policy": copy.deepcopy(DEFAULT_POLICY)}
        set_policy = AsyncMock()
        view = create_congestion_view(
            lambda user: user.id == 123, record, AsyncMock(return_value=record),
            set_policy, AsyncMock(),
        )
        admin = interaction(123)
        await button(view, "時間制限オン・オフ").callback(admin)
        confirm = admin.response.send_message.await_args.kwargs["view"]
        await button(confirm, "変更を確定").callback(admin)
        policy, revision, actor = set_policy.await_args.args
        assert policy["time_limits_enabled"] is True
        assert revision == 7 and actor == 123

    asyncio.run(scenario())


def test_instance_thresholds_are_available_from_discovered_machine_list():
    async def scenario():
        record = {"revision": 1, "policy": copy.deepcopy(DEFAULT_POLICY)}
        view = create_congestion_view(
            lambda user: user.id == 123, record, AsyncMock(return_value=record),
            AsyncMock(), AsyncMock(), machine_ids=("one", "two"),
        )
        instance_select = next(item for item in view.children
                               if getattr(item, "placeholder", "") == "号機別の接続数設定")
        assert [option.value for option in instance_select.options] == ["one", "two"]
        instance_select._values = ["two"]
        admin = interaction(123)
        admin.response.send_modal = AsyncMock()
        await instance_select.callback(admin)
        modal = admin.response.send_modal.await_args.args[0]
        assert modal.machine_id == "two"

    asyncio.run(scenario())
