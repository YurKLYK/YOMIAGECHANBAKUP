"""Observe congestion without changing Discord voice connections."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time

import aiohttp
import discord

from src.congestion_policy import THRESHOLDS, validate_policy
from src.control_api_sync import ControlAPIClient


logger = logging.getLogger(__name__)


class AdmissionLease:
    def __init__(self, manager, guild_id, token, *, request_id=None, lease_until=None,
                 user_id=None, plan=None):
        self.manager = manager
        self.guild_id = guild_id
        self.token = token
        self.task = None
        self.released = False
        self.request_id = request_id
        self.lease_until = lease_until
        self.claim_finished = False
        self.user_id = user_id
        self.plan = plan

    async def commit(self):
        if self.released:
            raise RuntimeError("接続枠が失効しました。")
        result = await self.manager._post("/v1/bot/congestion-slots/renew", {
            "guild_id": str(self.guild_id), "token": self.token, "connected": True,
        })
        if not result.get("renewed"):
            raise RuntimeError("接続枠の確定に失敗しました。")
        if self.request_id is not None:
            result = await self.manager._post("/v1/bot/congestion-waiters/finish", {
                "request_id": self.request_id, "machine_id": self.manager.observer.machine_id,
                "lease_until": self.lease_until, "success": True,
            })
            if not result.get("finished"):
                raise RuntimeError("待機要求の確定に失敗しました。")
            self.claim_finished = True
        self.manager.leases[self.guild_id] = self

    async def release(self):
        if self.released:
            return
        self.released = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.manager.leases.get(self.guild_id) is self:
            self.manager.leases.pop(self.guild_id, None)
        try:
            if self.request_id is not None and not self.claim_finished:
                await self.manager._post("/v1/bot/congestion-waiters/finish", {
                    "request_id": self.request_id, "machine_id": self.manager.observer.machine_id,
                    "lease_until": self.lease_until, "success": False,
                })
        finally:
            await self.manager._post("/v1/bot/congestion-slots/release", {
                "guild_id": str(self.guild_id), "token": self.token,
            })


class CongestionAdmission:
    """Optional connection boundary; ACTIVE remains disabled until queue integration."""

    def __init__(self, observer, *, base_url, secret):
        self.observer = observer
        self.base_url = base_url
        self.secret = secret
        self.leases = {}
        self.degraded = False
        self.ready = False
        self.unacked_notices = {}
        self.plan_access = None

    async def _post(self, path, payload):
        try:
            async with aiohttp.ClientSession() as session:
                return await asyncio.wait_for(
                    ControlAPIClient(self.base_url, self.secret, session).post(path, payload),
                    timeout=5,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise RuntimeError("接続管理APIを確認できません。少し待って再試行してください。") from error

    async def acquire(self, channel, *, validator=None, reason="", requester=None):
        try:
            async with aiohttp.ClientSession() as session:
                record = await asyncio.wait_for(
                    ControlAPIClient(self.base_url, self.secret, session).get(
                        "/v1/bot/congestion-policy"), timeout=5,
                )
            self.observer.update_policy(record)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            logger.warning("Congestion policy unavailable for new connection: %s", type(error).__name__)
            cached = self.observer.policy
            if cached is not None and cached["mode"] in {"OFF", "MONITOR", "DRY_RUN"}:
                return None
            raise RuntimeError("接続管理の設定を確認できません。少し待って再試行してください。") from error
        policy = self.observer.policy
        plan = None
        if requester is not None and self.plan_access is not None:
            plan = self.plan_access.plan_for(requester.id)
            if plan == "admin":
                plan = "rich"
        if policy["mode"] == "DRY_RUN":
            if plan is not None:
                try:
                    await self._post("/v1/bot/congestion-dry-run", {
                        "machine_id": self.observer.machine_id,
                        "guild_id": str(channel.guild.id),
                        "user_id": str(requester.id), "plan": plan,
                    })
                except RuntimeError:
                    logger.exception("Congestion dry-run observation failed: guild=%s", channel.guild.id)
            return None
        if policy["mode"] != "ACTIVE":
            return None
        if self.degraded or not self.ready:
            raise RuntimeError("接続管理の状態を確認できません。少し待って再試行してください。")
        result = await self._post("/v1/bot/congestion-slots/reserve", {
            "guild_id": str(channel.guild.id), "channel_id": str(channel.id),
            "machine_id": self.observer.machine_id,
            "user_id": str(requester.id) if plan is not None else None,
            "plan": plan,
        })
        if result.get("admitted"):
            return AdmissionLease(self, channel.guild.id, result["token"],
                                  user_id=requester.id if plan is not None else None,
                                  plan=plan)
        if not policy["queue_enabled"] or requester is None or self.plan_access is None:
            raise RuntimeError("接続枠が満員です。少し待って再試行してください。")
        return await self._wait_for_slot(channel, requester, validator)

    async def _wait_for_slot(self, channel, requester, validator):
        plan = self.plan_access.plan_for(requester.id)
        if plan == "admin":
            plan = "rich"
        request = await self._post("/v1/bot/congestion-waiters/enqueue", {
            "guild_id": str(channel.guild.id), "channel_id": str(channel.id),
            "machine_id": self.observer.machine_id, "user_id": str(requester.id),
            "plan": plan,
        })
        request_id = request["request_id"]
        manager = self

        class WaitView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=900)

            @discord.ui.button(label="現在の順位", style=discord.ButtonStyle.primary)
            async def position(self, interaction, _button):
                if interaction.user.id != requester.id:
                    await interaction.response.send_message("待機を登録した人だけが確認できます。", ephemeral=True)
                    return
                current = await manager._post("/v1/bot/congestion-waiters/status", {
                    "request_id": request_id, "guild_id": str(channel.guild.id),
                })
                if current["status"] in {"pending", "claimed"}:
                    message = f"現在 {current['position']} 番目です。順位は変わる場合があります。"
                else:
                    message = "この待機要求は終了しています。"
                await interaction.response.send_message(message, ephemeral=True)

            @discord.ui.button(label="待機を取り消す", style=discord.ButtonStyle.secondary)
            async def cancel(self, interaction, _button):
                if interaction.user.id != requester.id:
                    await interaction.response.send_message("待機を登録した人だけが取り消せます。", ephemeral=True)
                    return
                await manager._post("/v1/bot/congestion-waiters/cancel", {
                    "request_id": request_id, "guild_id": str(channel.guild.id),
                    "reason": "利用者が取り消し",
                })
                await interaction.response.send_message("待機を取り消しました。", ephemeral=True)

        status = await self._post("/v1/bot/congestion-waiters/status", {
            "request_id": request_id, "guild_id": str(channel.guild.id),
        })
        try:
            await requester.send(
                f"{channel.guild.name} のVC接続待機に登録しました。現在 {status.get('position', '?')} 番目です。"
                " 順位は上位プランの登録で変わる場合があります。空き枠は保証されません。"
                " 2号機なら混雑していない可能性があります: "
                "https://discord.com/oauth2/authorize?client_id=1563048922199359589",
                view=WaitView(),
            )
        except (discord.Forbidden, discord.HTTPException) as error:
            await self._post("/v1/bot/congestion-waiters/cancel", {
                "request_id": request_id, "guild_id": str(channel.guild.id),
                "reason": "待機案内を送信できない",
            })
            raise RuntimeError("待機案内のDMを送れません。DMを受け取れる設定にして再試行してください。") from error
        try:
            for check in range(180):
                if validator is not None:
                    valid = validator()
                    if inspect.isawaitable(valid):
                        valid = await valid
                    if not valid:
                        raise RuntimeError("VCから退出したため待機を取り消しました。")
                if check and check % 6 == 0:
                    current_plan = self.plan_access.plan_for(requester.id)
                    if current_plan == "admin":
                        current_plan = "rich"
                    if current_plan != plan:
                        await self._post("/v1/bot/congestion-waiters/plan", {
                            "request_id": request_id, "guild_id": str(channel.guild.id),
                            "plan": current_plan,
                        })
                        plan = current_plan
                status = await self._post("/v1/bot/congestion-waiters/status", {
                    "request_id": request_id, "guild_id": str(channel.guild.id),
                })
                if status["status"] not in {"pending", "claimed"}:
                    raise RuntimeError("待機が終了しました。再度接続を試してください。")
                result = await self._post("/v1/bot/congestion-slots/reserve", {
                    "guild_id": str(channel.guild.id), "channel_id": str(channel.id),
                    "machine_id": self.observer.machine_id, "request_id": request_id,
                    "user_id": str(requester.id), "plan": plan,
                })
                if result.get("admitted"):
                    return AdmissionLease(self, channel.guild.id, result["token"],
                                          request_id=request_id, lease_until=result["expires_at"],
                                          user_id=requester.id, plan=plan)
                await asyncio.sleep(5)
            raise RuntimeError("待機期限が切れました。再度接続を試してください。")
        except BaseException:
            try:
                await self._post("/v1/bot/congestion-waiters/cancel", {
                    "request_id": request_id, "guild_id": str(channel.guild.id),
                    "reason": "待機処理を終了",
                })
            except Exception:
                logger.exception("Congestion waiter cancellation failed: request=%s", request_id)
            raise

    async def release(self, guild_id):
        lease = self.leases.get(guild_id)
        if lease is not None:
            await lease.release()

    async def run_reconcile(self, client, *, interval=10):
        """One bounded task renews all active slots and adopts reconnect state."""
        while True:
            connected = {
                str(voice.guild.id): str(voice.channel.id)
                for voice in client.voice_clients
                if voice.is_connected() and voice.channel is not None
            }
            try:
                entries = []
                for guild_id, channel_id in connected.items():
                    lease = self.leases.get(int(guild_id))
                    user_id = lease.user_id if lease is not None else None
                    plan = None
                    if user_id is not None and self.plan_access is not None:
                        plan = self.plan_access.plan_for(user_id)
                        if plan == "admin":
                            plan = "rich"
                    entries.append({"guild_id": guild_id, "channel_id": channel_id,
                                    "user_id": user_id, "plan": plan})
                result = await self._post("/v1/bot/congestion-slots/sync", {
                    "machine_id": self.observer.machine_id,
                    "state": self.observer.snapshot.get("state", "UNKNOWN"),
                    "connections": entries,
                })
                tokens = result["tokens"]
                for guild_id, token in tokens.items():
                    numeric_id = int(guild_id)
                    current = self.leases.get(numeric_id)
                    if current is None:
                        metadata = result.get("sessions", {}).get(guild_id, {})
                        self.leases[numeric_id] = AdmissionLease(
                            self, numeric_id, token,
                            user_id=int(metadata["user_id"]) if metadata.get("user_id") else None,
                            plan=metadata.get("plan"),
                        )
                    elif current.token != token:
                        raise RuntimeError("接続枠の所有情報が一致しません。")
                    else:
                        metadata = result.get("sessions", {}).get(guild_id, {})
                        current.plan = metadata.get("plan")
                for guild_id in tuple(self.leases):
                    if str(guild_id) not in connected:
                        self.leases.pop(guild_id).released = True
                if self.degraded:
                    logger.info("Congestion slot reconciliation recovered")
                self.degraded = False
                self.ready = True
            except asyncio.CancelledError:
                raise
            except Exception:
                self.degraded = True
                logger.exception("Congestion slot reconciliation failed")
            await asyncio.sleep(interval)

    async def run_rotation(self, client, on_rotate, *, interval=30):
        """Notify before rotation and keep all failures within this optional task."""
        while True:
            try:
                result = await self._post("/v1/bot/congestion-rotation/actions", {
                    "machine_id": self.observer.machine_id,
                })
                for item in result.get("actions", []):
                    if item["action"] == "notify":
                        key = (item["token"], item["minutes"])
                        if time.time() - self.unacked_notices.get(key, 0) < 300:
                            continue
                        delivered = False
                        try:
                            user = client.get_user(int(item["user_id"]))
                            if user is None:
                                user = await asyncio.wait_for(client.fetch_user(int(item["user_id"])), timeout=5)
                            await user.send(
                                "現在VCが混雑しており、待機者がいます。"
                                f"利用時間による交代予定まで約{item['minutes']}分です。"
                                f"予定時刻: <t:{item['deadline_at']}:F>。"
                                "交代後も、空きがあれば通常どおり接続できます。"
                            )
                            delivered = True
                            self.unacked_notices[key] = time.time()
                        except (discord.Forbidden, discord.HTTPException, asyncio.TimeoutError):
                            logger.warning("Congestion rotation notice unavailable: guild=%s user=%s",
                                           item["guild_id"], item["user_id"])
                        await self._post("/v1/bot/congestion-rotation/notice", {
                            "token": item["token"], "minutes": item["minutes"],
                            "delivered": delivered,
                        })
                        self.unacked_notices.pop(key, None)
                    elif item["action"] == "cancel":
                        try:
                            user = client.get_user(int(item["user_id"]))
                            if user is None:
                                user = await asyncio.wait_for(client.fetch_user(int(item["user_id"])), timeout=5)
                            await user.send("混雑が解消または混雑管理が停止したため、VCの交代予定は取り消されました。")
                        except (discord.Forbidden, discord.HTTPException, asyncio.TimeoutError):
                            logger.warning("Congestion rotation cancellation notice unavailable: guild=%s",
                                           item["guild_id"])
                    elif item["action"] == "disconnect":
                        lease = self.leases.get(int(item["guild_id"]))
                        if lease is None or lease.token != item["token"]:
                            logger.warning("Stale congestion rotation skipped: guild=%s", item["guild_id"])
                            continue
                        result = await self._post("/v1/bot/congestion-rotation/cut", {
                            "token": item["token"], "machine_id": self.observer.machine_id,
                        })
                        if result.get("authorized"):
                            await on_rotate(int(item["guild_id"]))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Congestion rotation loop failed")
            await asyncio.sleep(interval)


class CongestionObserver:
    def __init__(self, machine_id: str):
        self.machine_id = machine_id
        self.policy = None
        self.revision = None
        self.state = "DEGRADED"
        self.reason = "policy_unavailable"
        self.candidate = None
        self.candidate_since = None
        self.changed_at = None
        self.last_glitch_count = None
        self.snapshot = {"mode": "UNKNOWN", "state": self.state, "reason": self.reason}

    def update_policy(self, payload):
        if not isinstance(payload, dict) or type(payload.get("revision")) is not int:
            raise ValueError("Invalid congestion policy revision")
        policy = validate_policy(payload.get("policy"))
        self.policy = policy
        self.revision = payload["revision"]

    def evaluate(self, sample, *, now=None):
        now = time.time() if now is None else now
        policy = self.policy
        mode = policy["mode"] if policy is not None else "UNKNOWN"
        measured_at = sample.get("collected_at") if isinstance(sample, dict) else None
        bot = sample.get("bot") if isinstance(sample, dict) else None
        count = bot.get("voice_connections") if isinstance(bot, dict) else None
        if policy is None:
            target, reason = "DEGRADED", "policy_unavailable"
        elif mode == "OFF":
            target, reason = "UNKNOWN", "mode_off"
        elif (not isinstance(sample, dict) or not sample.get("available")
              or not isinstance(measured_at, (int, float)) or now - measured_at > 30
              or measured_at > now + 5 or type(count) is not int or count < 0):
            target, reason = "DEGRADED", "performance_unavailable"
        else:
            thresholds = policy["instances"].get(self.machine_id) or policy["global"]
            if any(thresholds[key] is None for key in THRESHOLDS):
                target, reason = "DEGRADED", "thresholds_unconfigured"
            elif count >= thresholds["safety_limit"]:
                target, reason = "CRITICAL", "safety_limit_reached"
            elif count >= thresholds["queue_connections"]:
                target, reason = "CONGESTED", "queue_threshold_reached"
            elif count >= thresholds["busy_connections"]:
                target, reason = "BUSY", "busy_threshold_reached"
            elif count <= thresholds["clear_connections"]:
                target, reason = "NORMAL", "below_clear_threshold"
            else:
                target, reason = self.state, "hysteresis_band"

        # Missing monitoring data must become visible immediately. Count-based
        # changes use dwell time and cooldown to avoid flapping.
        immediate = target in {"DEGRADED", "UNKNOWN", "CRITICAL"}
        if target == self.state:
            self.candidate = self.candidate_since = None
            self.reason = reason
        elif immediate or self.state in {"DEGRADED", "UNKNOWN"} and target == "NORMAL":
            self._change(target, reason, now)
        else:
            if self.candidate != target:
                self.candidate, self.candidate_since = target, now
            dwell = policy["clear_seconds"] if target == "NORMAL" else policy["busy_seconds"]
            cooled = self.changed_at is None or now - self.changed_at >= policy["cooldown_seconds"]
            if now - self.candidate_since >= dwell and cooled:
                self._change(target, reason, now)

        events = sample.get("events") if isinstance(sample, dict) else None
        glitches = events.get("audio_glitches") if isinstance(events, dict) else None
        glitch_count = glitches.get("count") if isinstance(glitches, dict) else None
        new_glitches = None
        if type(glitch_count) is int and glitch_count >= 0:
            if self.last_glitch_count is not None and glitch_count >= self.last_glitch_count:
                new_glitches = glitch_count - self.last_glitch_count
            self.last_glitch_count = glitch_count
        self.snapshot = {
            "mode": mode, "state": self.state, "reason": self.reason,
            "revision": self.revision, "voice_connections": count,
            "new_audio_glitches": new_glitches, "changed_at": self.changed_at,
            "observed_at": int(now), "enforcing": bool(policy and mode == "ACTIVE" and not policy["emergency_stop"]),
            "queue_enabled": bool(policy and policy["queue_enabled"]),
        }
        for state_name in ("NORMAL", "BUSY", "CONGESTED", "CRITICAL", "DEGRADED", "UNKNOWN"):
            self.snapshot["state_" + state_name.lower()] = int(self.state == state_name)
        for mode_name in ("OFF", "MONITOR", "DRY_RUN", "ACTIVE"):
            self.snapshot["mode_" + mode_name.lower()] = int(mode == mode_name)
        return self.snapshot

    def _change(self, target, reason, now):
        logger.info("congestion state: machine=%s %s->%s reason=%s", self.machine_id, self.state, target, reason)
        self.state, self.reason, self.changed_at = target, reason, int(now)
        self.candidate = self.candidate_since = None


async def run_observer(observer, perf_monitor, *, base_url, secret, interval=10):
    """Read a signed policy periodically; monitoring failures never block audio."""
    async with aiohttp.ClientSession() as session:
        api = ControlAPIClient(base_url, secret, session)
        next_policy_at = 0.0
        consecutive_failures = 0
        while True:
            now = time.time()
            if now >= next_policy_at:
                try:
                    observer.update_policy(await api.get("/v1/bot/congestion-policy"))
                    if consecutive_failures:
                        logger.info("Congestion policy refresh recovered after %s failures", consecutive_failures)
                    consecutive_failures = 0
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    observer.policy = None
                    consecutive_failures += 1
                    if consecutive_failures == 1 or consecutive_failures % 10 == 0:
                        logger.exception("Congestion policy refresh failed: consecutive=%s", consecutive_failures)
                next_policy_at = now + 30
            perf_monitor.congestion_snapshot = observer.evaluate(perf_monitor.latest, now=now)
            await asyncio.sleep(interval)
