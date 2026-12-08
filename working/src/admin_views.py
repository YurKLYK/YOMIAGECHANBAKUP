"""Developer administration modals and panel view."""

import copy
import logging

from src.custom_emojis import render as ui_emoji

import discord


def create_admin_control_view(
    is_bot_admin, database, update_presence, broadcast_admin_embed, restart,
    show_cache_stats=None, feedback=None, sync=None, free_grants=None, plan_access=None,
    show_performance=None, show_congestion=None,
) -> discord.ui.View:
    """Build the developer panel with injected state and actions."""

    class RestartReasonView(discord.ui.View):
        def __init__(self, owner_id):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.started = False
            for reason, label, emoji in (
                ("feature", "機能追加", "✨"),
                ("bugfix", "バグ修正", "🛠️"),
                ("maintenance", "メンテナンス", "🔄"),
            ):
                button = discord.ui.Button(label=label, emoji=ui_emoji(emoji),
                                           style=discord.ButtonStyle.secondary)

                async def selected(interaction, chosen=reason):
                    if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                        await interaction.response.send_message("この選択は操作を始めた管理者だけが使えます。", ephemeral=True)
                        return
                    if self.started:
                        await interaction.response.send_message("再起動の案内はすでに開始しています。", ephemeral=True)
                        return
                    self.started = True
                    for item in self.children:
                        item.disabled = True
                    await restart(interaction, chosen)

                button.callback = selected
                self.add_item(button)

    class FreeGrantModal(discord.ui.Modal):
        user_id = discord.ui.TextInput(label="DiscordユーザーID", max_length=20)
        plan = discord.ui.TextInput(label="プラン (light/premium/rich)", required=False, max_length=10)
        days = discord.ui.TextInput(label="日数", required=False, max_length=5)

        def __init__(self, action):
            super().__init__(title={"grant": "無料プラン付与", "extend": "無料プラン延長",
                                    "inspect": "無料プラン確認", "revoke": "無料プラン取り消し"}[action])
            self.action = action

        async def on_submit(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("管理者権限が必要です。", ephemeral=True)
                return
            if free_grants is None or plan_access is None:
                await interaction.response.send_message("無料付与機能が未設定です。Bot管理者に連絡してください。", ephemeral=True)
                return
            target = str(self.user_id.value).strip()
            try:
                if not target.isdecimal() or int(target) <= 0:
                    raise ValueError("DiscordユーザーIDを数字で入力してください。")
                if self.action == "inspect":
                    grant = free_grants.inspect(target)
                else:
                    days = int(str(self.days.value).strip()) if self.action != "revoke" else None
                    grant = free_grants.change(
                        self.action, target, interaction.user.id,
                        plan=str(self.plan.value).strip().lower(), days=days,
                    )
            except (ValueError, OverflowError) as error:
                await interaction.response.send_message(f"入力を確認してください: {error}", ephemeral=True)
                return
            from datetime import datetime, timezone
            paid = plan_access._plans.get(target, "free")
            if grant is None:
                detail = "有効な無料付与はありません。"
            else:
                expiry = datetime.fromtimestamp(grant[1], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                detail = f"無料付与: {grant[0]} / 期限: {expiry}"
            await interaction.response.send_message(
                f"ユーザーID: {target}\n{detail}\n有料プラン: {paid}\n現在の適用プラン: {plan_access.plan_for(target)}",
                ephemeral=True,
            )

    class AdminMaintenanceModal(discord.ui.Modal, title="メンテナンス設定"):
        enabled = discord.ui.TextInput(label="メンテナンス状態", placeholder="on または off", default="off", max_length=3)
        message = discord.ui.TextInput(label="案内文", placeholder="有効化時に全サーバーへ送信する文章", required=False, style=discord.TextStyle.paragraph, max_length=1500)

        async def on_submit(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この操作を実行する権限がありません。", ephemeral=True)
                return
            value = str(self.enabled.value).strip().lower()
            if value not in {"on", "off", "1", "0", "有効", "無効"}:
                await interaction.response.send_message("状態欄には on または off を入力してください。", ephemeral=True)
                return
            enabled = value in {"on", "1", "有効"}
            announcement = (str(self.message.value).strip() or "現在メンテナンス作業中です。作業の影響でBotが一時的に切断・停止する場合があります。").strip()
            await interaction.response.defer(ephemeral=True)
            database.set_bot_state("maintenance", "1" if enabled else "0")
            await update_presence()
            if not enabled:
                await interaction.edit_original_response(content="メンテナンス状態を解除しました。")
                return
            embed = discord.Embed(title="🔧 メンテナンスのお知らせ", description=announcement, color=0xF2B84B)
            embed.set_footer(text="YOMIAGECHAN 運営からのお知らせ")
            sent, failed, skipped = await broadcast_admin_embed(embed, "maintenance")
            await interaction.edit_original_response(content=f"メンテナンス状態に切り替えました。\n送信成功: {sent} / 送信失敗: {failed} / 送信先なし: {skipped}")

    class AdminUpdateModal(discord.ui.Modal, title="アップデート告知"):
        title_text = discord.ui.TextInput(label="タイトル", max_length=100)
        message = discord.ui.TextInput(label="本文", style=discord.TextStyle.paragraph, max_length=3000)
        version = discord.ui.TextInput(label="バージョン", required=False, max_length=30)

        async def on_submit(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この操作を実行する権限がありません。", ephemeral=True)
                return
            title = str(self.title_text.value).strip()
            message = str(self.message.value).strip()
            version = str(self.version.value).strip()
            if not title or not message:
                await interaction.response.send_message("タイトルと本文は必須です。", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            embed = discord.Embed(title=f"✨ {title}", description=message, color=0x38D878)
            if version:
                embed.add_field(name="バージョン", value=version, inline=True)
            embed.set_footer(text="YOMIAGECHAN アップデート情報")
            sent, failed, skipped = await broadcast_admin_embed(embed, "update")
            await interaction.edit_original_response(content=f"アップデート情報を送信しました。\n送信成功: {sent} / 送信失敗: {failed} / 送信先なし: {skipped}")

    class AdminControlView(discord.ui.View):
        class PlanGrantView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=300)

            async def interaction_check(self, interaction):
                if not is_bot_admin(interaction.user):
                    await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                    return False
                return True

            @discord.ui.button(label="プラン付与", style=discord.ButtonStyle.success)
            async def grant(self, interaction, _button):
                await interaction.response.send_modal(FreeGrantModal("grant"))

            @discord.ui.button(label="付与確認", style=discord.ButtonStyle.secondary)
            async def inspect(self, interaction, _button):
                await interaction.response.send_modal(FreeGrantModal("inspect"))

            @discord.ui.button(label="期間延長", style=discord.ButtonStyle.secondary)
            async def extend(self, interaction, _button):
                await interaction.response.send_modal(FreeGrantModal("extend"))

            @discord.ui.button(label="付与取り消し", style=discord.ButtonStyle.danger)
            async def revoke(self, interaction, _button):
                await interaction.response.send_modal(FreeGrantModal("revoke"))

        def __init__(self):
            super().__init__(timeout=600)

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="メンテナンス", style=discord.ButtonStyle.secondary, emoji=ui_emoji("🔧"), row=0)
        async def maintenance(self, interaction, _button):
            await interaction.response.send_modal(AdminMaintenanceModal())

        @discord.ui.button(label="アップデート告知", style=discord.ButtonStyle.success, emoji=ui_emoji("📢"), row=0)
        async def update(self, interaction, _button):
            await interaction.response.send_modal(AdminUpdateModal())

        @discord.ui.button(label="音声キャッシュ統計", style=discord.ButtonStyle.primary, emoji=ui_emoji("📋"), row=0)
        async def cache_stats(self, interaction, _button):
            if show_cache_stats is None:
                await interaction.response.send_message("音声キャッシュ統計は利用できません。", ephemeral=True)
                return
            await show_cache_stats(interaction)

        @discord.ui.button(label="パフォーマンス監視", style=discord.ButtonStyle.primary, emoji=ui_emoji("⚡"), row=0)
        async def performance(self, interaction, _button):
            if show_performance is None:
                await interaction.response.send_message("監視機能は利用できません。", ephemeral=True)
                return
            await show_performance(interaction)

        @discord.ui.button(label="フィードバック", style=discord.ButtonStyle.secondary, emoji=ui_emoji("📬"), row=1)
        async def feedback_button(self, interaction, _button):
            if feedback is not None:
                await feedback(interaction)

        @discord.ui.button(label="コマンド同期", style=discord.ButtonStyle.secondary, emoji=ui_emoji("🔁"), row=1)
        async def sync_button(self, interaction, _button):
            if sync is not None:
                await sync(interaction)

        @discord.ui.button(label="Bot再起動", style=discord.ButtonStyle.danger, emoji=ui_emoji("🔄"), row=1)
        async def restart_button(self, interaction, _button):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("管理者権限が必要です。", ephemeral=True)
                return
            await interaction.response.send_message(
                "再起動の理由を選んでください。選択後にVCへ音声で案内して再起動します。",
                view=RestartReasonView(interaction.user.id), ephemeral=True,
            )

        @discord.ui.button(label="プラン付与管理", style=discord.ButtonStyle.secondary, emoji=ui_emoji("🚀"), row=1)
        async def plan_grants(self, interaction, _button):
            await interaction.response.send_message(
                "無料付与・確認・延長・取り消しを選択してください。",
                view=self.PlanGrantView(), ephemeral=True,
            )

        @discord.ui.button(label="混雑・接続管理", style=discord.ButtonStyle.secondary, emoji=ui_emoji("⚡"), row=2)
        async def congestion(self, interaction, _button):
            if show_congestion is None:
                await interaction.response.send_message("混雑管理は利用できません。", ephemeral=True)
                return
            await show_congestion(interaction)

    return AdminControlView()


def create_congestion_view(is_bot_admin, policy_record, get_policy, set_policy, refresh,
                           show_history=None, machine_ids=(), show_waiters=None):
    """Build revision-safe monitoring controls for the developer panel."""

    class ConfirmPlanSettings(discord.ui.View):
        def __init__(self, owner_id, plan, priority, minutes):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.plan = plan
            self.priority = priority
            self.minutes = minutes
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="プラン設定を保存", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy["plans"][self.plan] = {
                    "priority": self.priority, "session_minutes": self.minutes,
                }
                from src.congestion_policy import validate_policy
                validate_policy(policy)
                await set_policy(policy, latest["revision"], interaction.user.id)
            except ValueError as error:
                self.used = False
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            except Exception:
                self.used = False
                logging.getLogger(__name__).exception("Congestion plan settings update failed")
                await interaction.response.send_message("プラン設定を保存できませんでした。画面を更新して再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message("プラン別設定を保存しました。", ephemeral=True)

    class PlanSettingsModal(discord.ui.Modal, title="プラン別の混雑設定"):
        priority = discord.ui.TextInput(label="接続優先度（0～100）", max_length=3)
        minutes = discord.ui.TextInput(
            label="混雑時の連続利用時間（分）", placeholder="空欄なら無制限",
            required=False, max_length=5,
        )

        def __init__(self, owner_id, plan):
            super().__init__()
            self.owner_id = owner_id
            self.plan = plan
            current = policy_record["policy"]["plans"][plan]
            self.priority.default = str(current["priority"])
            if current["session_minutes"] is not None:
                self.minutes.default = str(current["session_minutes"])

        async def on_submit(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return
            try:
                priority = int(self.priority.value)
                minutes = int(self.minutes.value) if self.minutes.value.strip() else None
                if not 0 <= priority <= 100 or minutes is not None and not 1 <= minutes <= 10080:
                    raise ValueError
            except ValueError:
                await interaction.response.send_message(
                    "優先度は0～100、利用時間は1～10080分または空欄で指定してください。",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                f"{self.plan}の優先度を{priority}、利用時間を"
                f"{'無制限' if minutes is None else str(minutes) + '分'}に変更しますか？",
                view=ConfirmPlanSettings(self.owner_id, self.plan, priority, minutes),
                ephemeral=True,
            )

    class PlanSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder="プラン別設定",
                options=[discord.SelectOption(label=plan.title(), value=plan)
                         for plan in policy_record["policy"]["plans"]],
            )

        async def callback(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                return
            await interaction.response.send_modal(PlanSettingsModal(interaction.user.id, self.values[0]))

    class ThresholdModal(discord.ui.Modal, title="接続数の設定"):
        clear = discord.ui.TextInput(label="混雑解除接続数", max_length=5)
        busy = discord.ui.TextInput(label="混雑判定開始接続数", max_length=5)
        queue = discord.ui.TextInput(label="待機列開始接続数", max_length=5)
        operational = discord.ui.TextInput(label="運用上限", max_length=5)
        safety = discord.ui.TextInput(label="安全上限", max_length=5)

        def __init__(self, owner_id, machine_id=None):
            super().__init__()
            self.owner_id = owner_id
            self.machine_id = machine_id
            current = (policy_record["policy"]["instances"].get(machine_id)
                       if machine_id is not None else None) or policy_record["policy"]["global"]
            for field, key in ((self.clear, "clear_connections"), (self.busy, "busy_connections"),
                               (self.queue, "queue_connections"), (self.operational, "operational_limit"),
                               (self.safety, "safety_limit")):
                if current[key] is not None:
                    field.default = str(current[key])

        async def on_submit(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return
            try:
                values = [int(field.value) for field in
                          (self.clear, self.busy, self.queue, self.operational, self.safety)]
                if not all(1 <= value <= 10000 for value in values) or values != sorted(values):
                    raise ValueError
            except ValueError:
                await interaction.response.send_message(
                    "5項目すべてに1～10000の整数を入力し、解除≤混雑≤待機≤運用≤安全の順にしてください。",
                    ephemeral=True,
                )
                return
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                thresholds = dict(zip(
                    ("clear_connections", "busy_connections", "queue_connections",
                     "operational_limit", "safety_limit"), values, strict=False,
                ))
                if self.machine_id is None:
                    policy["global"] = thresholds
                else:
                    policy["instances"][self.machine_id] = thresholds
                await set_policy(policy, latest["revision"], interaction.user.id)
            except Exception:
                logging.getLogger(__name__).exception("Congestion thresholds update failed")
                await interaction.response.send_message("接続数設定を保存できませんでした。画面を更新して再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message(
                f"{'全体' if self.machine_id is None else self.machine_id}の接続数設定を保存しました。"
                "ACTIVE以外では接続制限に使用しません。",
                ephemeral=True,
            )

    class InstanceSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder="号機別の接続数設定",
                options=[discord.SelectOption(label=machine_id[:100], value=machine_id)
                         for machine_id in machine_ids[:25]],
            )

        async def callback(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                return
            await interaction.response.send_modal(
                ThresholdModal(interaction.user.id, self.values[0]),
            )

    class ConfirmEmergencyStop(discord.ui.View):
        def __init__(self, owner_id):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="緊急停止を確定", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy["mode"] = "OFF"
                policy["emergency_stop"] = True
                await set_policy(policy, latest["revision"], interaction.user.id)
            except Exception:
                self.used = False
                logging.getLogger(__name__).exception("Congestion emergency stop failed")
                await interaction.response.send_message("緊急停止を保存できませんでした。画面を更新して再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message(
                "混雑管理を緊急停止しました。設定を解除するまでACTIVEには戻せません。",
                ephemeral=True,
            )

    class ConfirmEmergencyResume(discord.ui.View):
        def __init__(self, owner_id):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="停止状態を解除", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy["mode"] = "OFF"
                policy["emergency_stop"] = False
                await set_policy(policy, latest["revision"], interaction.user.id)
            except Exception:
                self.used = False
                logging.getLogger(__name__).exception("Congestion emergency resume failed")
                await interaction.response.send_message("停止状態を解除できませんでした。画面を更新して再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message(
                "緊急停止状態を解除しました。運用モードはOFFのままです。",
                ephemeral=True,
            )

    class ConfirmModeView(discord.ui.View):
        def __init__(self, owner_id, target_mode):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.target_mode = target_mode
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="変更を確定", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            if self.target_mode not in {"OFF", "MONITOR", "DRY_RUN"}:
                await interaction.response.send_message("この運用モードは現在選択できません。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy["mode"] = self.target_mode
                await set_policy(policy, latest["revision"], interaction.user.id)
            except Exception as error:
                logging.getLogger(__name__).exception("Congestion mode update failed")
                self.used = False
                message = ("設定が更新されています。混雑管理画面を開き直してください。"
                           if getattr(error, "status", None) == 409
                           else "運用モードの変更に失敗しました。少し待って再試行してください。")
                await interaction.response.send_message(message, ephemeral=True)
                return
            await interaction.response.send_message(
                f"運用モードを{self.target_mode}に変更しました。接続制限と実際の待機列は動作しません。",
                ephemeral=True,
            )

    class ConfirmQueueView(discord.ui.View):
        def __init__(self, owner_id):
            super().__init__(timeout=120)
            self.owner_id = owner_id
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="変更を確定", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy["queue_enabled"] = not policy["queue_enabled"]
                await set_policy(policy, latest["revision"], interaction.user.id)
            except Exception as error:
                logging.getLogger(__name__).exception("Congestion queue setting update failed")
                self.used = False
                message = ("設定が更新されています。混雑管理画面を開き直してください。"
                           if getattr(error, "status", None) == 409
                           else "待機列設定の変更に失敗しました。少し待って再試行してください。")
                await interaction.response.send_message(message, ephemeral=True)
                return
            await interaction.response.send_message(
                "待機列設定を" + ("オン" if policy["queue_enabled"] else "オフ") + "にしました。"
                "現在は監視専用のため実際の待機列は動作しません。", ephemeral=True,
            )

    class ConfirmFlagView(discord.ui.View):
        def __init__(self, owner_id, key, label):
            super().__init__(timeout=120)
            self.owner_id, self.key, self.label = owner_id, key, label
            self.used = False

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user) or interaction.user.id != self.owner_id:
                await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="変更を確定", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, _button):
            if self.used:
                await interaction.response.send_message("この確認は使用済みです。", ephemeral=True)
                return
            self.used = True
            try:
                latest = await get_policy()
                if latest["revision"] != policy_record["revision"]:
                    await interaction.response.send_message("設定が更新されています。混雑管理画面を開き直してください。", ephemeral=True)
                    return
                policy = copy.deepcopy(latest["policy"])
                policy[self.key] = not policy[self.key]
                from src.congestion_policy import validate_policy
                validate_policy(policy)
                await set_policy(policy, latest["revision"], interaction.user.id)
            except ValueError as error:
                self.used = False
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            except Exception:
                self.used = False
                logging.getLogger(__name__).exception("Congestion flag update failed: key=%s", self.key)
                await interaction.response.send_message("設定を保存できませんでした。画面を更新して再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message(
                f"{self.label}を{'オン' if policy[self.key] else 'オフ'}にしました。",
                ephemeral=True,
            )

    class ModeSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(
                placeholder="運用モードを選択",
                options=[
                    discord.SelectOption(label="OFF", value="OFF", description="混雑判定を停止"),
                    discord.SelectOption(label="MONITOR", value="MONITOR", description="混雑状態を監視のみ"),
                    discord.SelectOption(label="DRY_RUN", value="DRY_RUN", description="接続要求を模擬判定"),
                ],
            )

        async def callback(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                return
            target_mode = self.values[0]
            if target_mode not in {"OFF", "MONITOR", "DRY_RUN"}:
                await interaction.response.send_message("この運用モードは現在選択できません。", ephemeral=True)
                return
            current_mode = policy_record["policy"]["mode"]
            if target_mode == current_mode:
                await interaction.response.send_message("すでに選択した運用モードです。", ephemeral=True)
                return
            await interaction.response.send_message(
                f"運用モードを{current_mode}から{target_mode}へ変更しますか？"
                " 接続制限と実際の待機列は動作しません。",
                view=ConfirmModeView(interaction.user.id, target_mode), ephemeral=True,
            )

    class CongestionView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=300)
            self.add_item(ModeSelect())
            self.add_item(PlanSelect())
            if machine_ids:
                self.add_item(InstanceSelect())

        async def interaction_check(self, interaction):
            if not is_bot_admin(interaction.user):
                await interaction.response.send_message("この管理パネルを使う権限がありません。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="待機列オン・オフ", style=discord.ButtonStyle.secondary)
        async def queue_toggle(self, interaction, _button):
            current = "オン" if policy_record["policy"]["queue_enabled"] else "オフ"
            target = "オフ" if current == "オン" else "オン"
            await interaction.response.send_message(
                f"待機列設定を{current}から{target}に変更しますか？"
                " 現在は監視専用のため接続に影響しません。",
                view=ConfirmQueueView(interaction.user.id), ephemeral=True,
            )

        @discord.ui.button(label="接続数設定", style=discord.ButtonStyle.secondary)
        async def thresholds(self, interaction, _button):
            await interaction.response.send_modal(ThresholdModal(interaction.user.id))

        @discord.ui.button(label="時間制限オン・オフ", style=discord.ButtonStyle.secondary)
        async def time_limit_toggle(self, interaction, _button):
            await interaction.response.send_message(
                "混雑時の利用時間制限設定を変更しますか？ACTIVE以外では実際の切断は行いません。",
                view=ConfirmFlagView(interaction.user.id, "time_limits_enabled", "利用時間制限"),
                ephemeral=True,
            )

        @discord.ui.button(label="負荷連動オン・オフ", style=discord.ButtonStyle.secondary)
        async def load_toggle(self, interaction, _button):
            await interaction.response.send_message(
                "負荷連動の設定を変更しますか？ACTIVE以外では接続制限は行いません。",
                view=ConfirmFlagView(interaction.user.id, "load_control_enabled", "負荷連動"),
                ephemeral=True,
            )

        @discord.ui.button(label="緊急停止", style=discord.ButtonStyle.danger)
        async def emergency(self, interaction, _button):
            await interaction.response.send_message(
                "混雑管理をOFFにし、待機要求を取り消して緊急停止状態を保存しますか？既存VCは切断しません。",
                view=ConfirmEmergencyStop(interaction.user.id), ephemeral=True,
            )

        @discord.ui.button(label="緊急停止解除", style=discord.ButtonStyle.secondary)
        async def emergency_resume(self, interaction, _button):
            if not policy_record["policy"]["emergency_stop"]:
                await interaction.response.send_message("緊急停止中ではありません。", ephemeral=True)
                return
            await interaction.response.send_message(
                "緊急停止状態を解除しますか？運用モードはOFFのままです。",
                view=ConfirmEmergencyResume(interaction.user.id), ephemeral=True,
            )

        @discord.ui.button(label="更新", style=discord.ButtonStyle.secondary)
        async def refresh_button(self, interaction, _button):
            await refresh(interaction)

        @discord.ui.button(label="状態履歴", style=discord.ButtonStyle.secondary)
        async def history_button(self, interaction, _button):
            if show_history is None:
                await interaction.response.send_message("履歴は利用できません。", ephemeral=True)
                return
            await show_history(interaction)

        @discord.ui.button(label="待機列管理", style=discord.ButtonStyle.secondary)
        async def waiters_button(self, interaction, _button):
            if show_waiters is None:
                await interaction.response.send_message("待機列管理は利用できません。", ephemeral=True)
                return
            await show_waiters(interaction)

    return CongestionView()
