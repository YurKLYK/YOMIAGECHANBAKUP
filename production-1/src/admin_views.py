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


def create_congestion_view(is_bot_admin, policy_record, get_policy, set_policy, refresh, show_history=None):
    """Build a revision-safe queue switch for the developer panel."""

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
                "現在はMONITORのため実際の待機列は動作しません。", ephemeral=True,
            )

    class CongestionView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=300)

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
                " MONITOR中は接続に影響しません。",
                view=ConfirmQueueView(interaction.user.id), ephemeral=True,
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

    return CongestionView()
