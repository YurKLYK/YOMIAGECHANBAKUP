from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import string
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlencode, urlparse

import httpx
import stripe
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from src.plan_access import CHIME_SCHEDULE_LIMITS, TRIGGER_LIMITS

from . import performance as performance_stats
from . import congestion
from .billing import BillingService, SUBSCRIPTION_EVENTS, subscription_id_from_event
from .config import Settings
# 移動前の api_server.app から参照するコードとの互換性を保つため、モデルを再公開する。
from .models import (
    ADMIN_ACTIONS as ADMIN_ACTIONS,
    ALLOWED_ACTIONS as ALLOWED_ACTIONS,
    ASSET_ACTION_PURPOSE,
    PERSONAL_ACTIONS,
    USER_ACTIONS,
    AckRequest,
    BoostRequest,
    BotBoostRequest,
    BotHeartbeatRequest,
    BotFreeGrantSnapshot,
    CCFoliaMessage,
    ChimeEntry as ChimeEntry,
    ChimeScheduleAssetPayload as ChimeScheduleAssetPayload,
    ChimeSchedulePayload as ChimeSchedulePayload,
    CheckoutRequest,
    CommandRequest,
    DeleteTriggerPayload as DeleteTriggerPayload,
    HourlyChimePayload as HourlyChimePayload,
    MessageSourcePayload as MessageSourcePayload,
    MixPayload as MixPayload,
    MusicTitlePayload as MusicTitlePayload,
    NotificationPayload as NotificationPayload,
    PAYLOAD_MODELS,
    PlaylistDeletePayload as PlaylistDeletePayload,
    PlaylistPayload as PlaylistPayload,
    RadioQualityPayload as RadioQualityPayload,
    SnapshotRequest,
    SystemMessagePayload as SystemMessagePayload,
    TriggerAssetPayload as TriggerAssetPayload,
    TriggerRolePayload as TriggerRolePayload,
    VoiceMessagePayload as VoiceMessagePayload,
)
from .store import Store


SESSION_COOKIE = "__Host-yomiage_session"
STATE_COOKIE = "__Host-yomiage_oauth_state"
DAY_SECONDS = 24 * 60 * 60
SESSION_SECONDS = 7 * DAY_SECONDS
ASSET_TTL_SECONDS = DAY_SECONDS
SNAPSHOT_FRESH_SECONDS = 120
ADMINISTRATOR = 0x8
AUDIO_EXTENSIONS = {"wav", "mp3", "m4a", "aac", "ogg", "flac", "opus"}
MP3_ASSET_ACTIONS = {
    "set_join_sound_asset",
    "set_hourly_chime_asset",
    "set_hourly_chime_schedule_asset",
}


def audio_signature_ok(extension: str, data: bytes) -> bool:
    if extension == "wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if extension == "mp3":
        return data.startswith(b"ID3") or (len(data) > 2 and data[0] == 0xff and data[1] & 0xe0 == 0xe0)
    if extension == "m4a":
        return len(data) > 12 and data[4:8] == b"ftyp"
    if extension == "aac":
        return len(data) > 2 and data[0] == 0xff and data[1] & 0xf0 == 0xf0
    if extension == "ogg":
        return data.startswith(b"OggS")
    if extension == "opus":
        return data.startswith(b"OggS") and b"OpusHead" in data[:128]
    if extension == "flac":
        return data.startswith(b"fLaC")
    return False


def audio_decodes(path: str) -> bool:
    try:
        result = subprocess.run(
            ["/usr/bin/ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_type", "-of", "json", path],
            capture_output=True, timeout=5, check=False,
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode != 0:
        return False
    try:
        streams = json.loads(result.stdout).get("streams", [])
    except (ValueError, AttributeError):
        return False
    return any(stream.get("codec_type") == "audio" for stream in streams if isinstance(stream, dict))


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class DiscordAPI:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def token(self, form: dict[str, str]) -> dict:
        response = await self.client.post("https://discord.com/api/v10/oauth2/token", data=form,
                                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        if response.status_code != 200:
            raise HTTPException(401, "Discord authentication failed")
        return response.json()

    async def user(self, access_token: str) -> dict:
        response = await self.client.get("https://discord.com/api/v10/users/@me",
                                         headers={"Authorization": "Bearer " + access_token})
        if response.status_code != 200:
            raise HTTPException(401, "Discord session expired")
        return response.json()

    async def guilds(self, access_token: str) -> list[dict]:
        response = await self.client.get("https://discord.com/api/v10/users/@me/guilds",
                                         headers={"Authorization": "Bearer " + access_token})
        if response.status_code != 200:
            raise HTTPException(503, "Discord permissions unavailable")
        data = response.json()
        if not isinstance(data, list):
            raise HTTPException(503, "Discord permissions unavailable")
        return data


def notify_bot(settings: Settings):
    path = settings.bot_notify_socket
    if path is None:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"1", str(path))
    except OSError:
        # 通知に失敗してもSQLiteのキューは残り、Botの定期照合で取得される。
        pass


def _prepare_command_payload(
    command: CommandRequest,
    guild: dict[str, Any],
    user_id: str,
    billing: BillingService,
    store: Store,
) -> dict[str, Any]:
    """ダッシュボードからの操作を検証し、Botキューへ渡す値を作る。"""
    payload = dict(command.payload)
    model = PAYLOAD_MODELS.get(command.action)
    if model is not None:
        try:
            payload = model.model_validate(payload).model_dump()
        except ValidationError:
            raise HTTPException(422, "Invalid setting") from None
    if command.action == "set_notification_settings":
        channel_ids = {str(channel.get("id", "")) for channel in guild.get("channels", [])}
        notification_channel_id = payload["channel_id"]
        radio_channel_id = payload["radio_notification_channel_id"]
        if (
            (notification_channel_id and notification_channel_id not in channel_ids)
            or (radio_channel_id and radio_channel_id not in channel_ids)
            or (payload["radio_start_notifications"] and not radio_channel_id)
        ):
            raise HTTPException(422, "Invalid notification channel")
    if command.action in {"save_music_playlist", "delete_music_playlist"}:
        existing_ids = {str(item.get("id", "")) for item in guild.get("music_playlists", [])}
        playlist_id = payload["playlist_id"]
        if playlist_id and playlist_id not in existing_ids:
            raise HTTPException(404, "Playlist not found")
        if command.action == "save_music_playlist" and not playlist_id:
            if len(existing_ids) >= 20:
                raise HTTPException(409, "Playlist limit reached")
            payload["playlist_id"] = secrets.token_hex(16)
    plan = billing.entitlements(user_id)["plan"]
    if command.action == "set_trigger_role":
        role_ids = {str(role.get("id", "")) for role in guild.get("roles", [])}
        if payload["role_id"] and payload["role_id"] not in role_ids:
            raise HTTPException(422, "Invalid role")
    if command.action == "set_trigger_asset":
        existing = {str(item.get("trigger", "")) for item in guild.get("triggers", [])}
        limit = None if plan == "admin" else TRIGGER_LIMITS[plan]
        if payload["trigger"] not in existing and limit is not None and len(existing) >= limit:
            raise HTTPException(409, "Trigger limit reached")
    if command.action == "set_hourly_chime_schedule":
        existing_count = len((guild.get("hourly_chime") or {}).get("schedule") or [])
        limit = None if plan == "admin" else max(CHIME_SCHEDULE_LIMITS[plan], existing_count)
        if limit is not None and len(payload["schedule"]) > limit:
            raise HTTPException(409, "Chime schedule limit reached")
    if command.action == "set_music_title_announce" and plan not in {"light", "premium", "rich", "admin"}:
        raise HTTPException(403, "Light plan required")
    if command.action == "set_message_source_settings" and payload.get("bert_pronunciation_enabled") is True and plan not in {"premium", "rich", "admin"}:
        raise HTTPException(403, "Premium plan required")
    if command.action == "set_system_message_template" and plan not in {"premium", "rich", "admin"}:
        raise HTTPException(403, "Premium plan required")
    if command.action in ASSET_ACTION_PURPOSE:
        asset_id = str(payload.get("asset_id", ""))
        asset = store.get_asset(asset_id)
        if (
            asset is None
            or asset["owner_user_id"] != user_id
            or asset["guild_id"] != command.guild_id
            or asset["purpose"] != ASSET_ACTION_PURPOSE[command.action]
            or int(time.time()) - int(asset["created_at"]) > ASSET_TTL_SECONDS
        ):
            raise HTTPException(403, "Audio asset access denied")
        if command.action in MP3_ASSET_ACTIONS and asset["extension"] != ".mp3":
            raise HTTPException(422, "MP3 is required")
        payload["extension"] = asset["extension"]
    if command.action in PERSONAL_ACTIONS and str(payload.get("user_id", user_id)) != user_id:
        raise HTTPException(403, "Cannot change another user's settings")
    if command.action in PERSONAL_ACTIONS:
        payload["user_id"] = user_id
    payload["requester_id"] = int(user_id)
    payload.pop("guild_id", None)
    payload.pop("action", None)
    return payload


def create_app(settings: Settings | None = None, *, discord_api: Any = None,
               stripe_client: Any = None) -> FastAPI:
    settings = settings or Settings.from_env()
    try:
        cipher = Fernet(settings.session_key.encode())
    except (ValueError, TypeError) as error:
        raise ValueError("API_SESSION_KEY must be a Fernet key") from error
    store = Store(settings.db_path)
    billing = BillingService(store, prices=settings.stripe_prices, admin_user_id=settings.admin_user_id)
    payment_client = stripe_client or (stripe.StripeClient(settings.stripe_api_key, stripe_version="2026-07-29.dahlia")
                                       if settings.billing_enabled else None)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async def performance_maintenance():
            while True:
                try:
                    await asyncio.to_thread(performance_stats.maintain, store)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Performance maintenance failed")
                await asyncio.sleep(60)
        maintenance = asyncio.create_task(performance_maintenance())
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                app.state.discord = DiscordAPI(client) if discord_api is None else discord_api
                yield
        finally:
            maintenance.cancel()
            try:
                await maintenance
            except asyncio.CancelledError:
                pass

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.settings = settings
    app.state.billing = billing
    app.add_middleware(CORSMiddleware, allow_origins=[settings.dashboard_origin],
                       allow_credentials=True, allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-Yomiage-CSRF"])

    @app.middleware("http")
    async def body_limit(request: Request, call_next):
        path = request.url.path
        limit = (8192 if path == "/v1/ccfolia/message"
                 else 10 * 1024 * 1024 if path == "/v1/assets"
                 else 8 * 1024 * 1024 if path == "/v1/bot/snapshot"
                 else 128 * 1024)
        if request.method == "POST" and path in {"/v1/assets", "/v1/bot/snapshot"}:
            try:
                rate_limit("large-body:" + path + ":" + client_ip(request),
                           limit=12 if path == "/v1/bot/snapshot" else 30, seconds=60)
                if path == "/v1/assets":
                    csrf_required(request, await session_required(request))
                elif (not request.headers.get("X-Yomiage-Timestamp", "").isdigit()
                      or len(request.headers.get("X-Yomiage-Nonce", "")) != 32
                      or len(request.headers.get("X-Yomiage-Signature", "")) != 64):
                    raise HTTPException(401, "Unauthorized")
            except HTTPException as error:
                return JSONResponse({"detail": error.detail}, status_code=error.status_code)
        content_length = request.headers.get("content-length")
        if content_length and (not content_length.isdigit() or int(content_length) > limit):
            return (JSONResponse({"error": "request_too_large"}, status_code=413)
                    if path == "/v1/ccfolia/message" else Response(status_code=413))
        if request.method in {"POST", "PUT", "PATCH"}:
            length = 0
            chunks = []
            async for chunk in request.stream():
                length += len(chunk)
                if length > limit:
                    return (JSONResponse({"error": "request_too_large"}, status_code=413)
                            if path == "/v1/ccfolia/message" else Response(status_code=413))
                chunks.append(chunk)
            request._body = b"".join(chunks)
            chunks.clear()
        return await call_next(request)

    @app.middleware("http")
    async def ccfolia_cors(request: Request, call_next):
        if request.url.path not in {"/v1/ccfolia/status", "/v1/ccfolia/message"}:
            return await call_next(request)
        if request.method == "OPTIONS":
            response = Response(status_code=204)
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Yomiage-CCFOLIA-Key"
            response.headers["Access-Control-Max-Age"] = "600"
        else:
            response = await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = "*"
        if "Access-Control-Allow-Credentials" in response.headers:
            del response.headers["Access-Control-Allow-Credentials"]
        return response

    def origin_required(request: Request):
        if request.headers.get("origin") != settings.dashboard_origin:
            raise HTTPException(403, "Invalid origin")

    def rate_limit(key: str, *, limit: int, seconds: int):
        if not store.consume_rate(digest(key), limit=limit, window_seconds=seconds):
            raise HTTPException(429, "Too many requests")

    def client_ip(request: Request) -> str:
        forwarded = request.headers.get("CF-Connecting-IP", "")
        if forwarded:
            try:
                return str(ipaddress.ip_address(forwarded))
            except ValueError:
                raise HTTPException(400, "Invalid client address") from None
        return request.client.host if request.client else "unknown"

    async def bot_required(request: Request):
        timestamp = request.headers.get("X-Yomiage-Timestamp", "")
        nonce = request.headers.get("X-Yomiage-Nonce", "")
        signature = request.headers.get("X-Yomiage-Signature", "")
        if not timestamp.isdigit() or abs(int(time.time()) - int(timestamp)) > 120:
            raise HTTPException(401, "Unauthorized")
        if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
            raise HTTPException(401, "Unauthorized")
        body_hash = hashlib.sha256(await request.body()).hexdigest()
        canonical = "\n".join([request.method, request.url.path, timestamp, nonce, body_hash])
        expected = hmac.new(settings.bot_secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(401, "Unauthorized")
        if not store.consume_bot_nonce(nonce, int(timestamp) + 120):
            raise HTTPException(401, "Unauthorized")

    async def session_required(request: Request) -> dict:
        raw = request.cookies.get(SESSION_COOKIE, "")
        if len(raw) != 64:
            raise HTTPException(401, "Login required")
        session = store.get_session(digest(raw))
        if not session:
            raise HTTPException(401, "Login required")
        return session

    def csrf_required(request: Request, session: dict):
        origin_required(request)
        token = request.headers.get("X-Yomiage-CSRF", "")
        if not token or not hmac.compare_digest(session["csrf_hash"], digest(token)):
            raise HTTPException(403, "Invalid form token")

    def csrf_for(raw_session: str) -> str:
        return hmac.new(settings.session_key.encode(),
                        ("csrf:" + raw_session).encode(), hashlib.sha256).hexdigest()

    async def access_token(session: dict) -> str:
        try:
            token = cipher.decrypt(session["access_token_cipher"].encode()).decode()
            refresh = cipher.decrypt(session["refresh_token_cipher"].encode()).decode()
        except (InvalidToken, UnicodeDecodeError):
            raise HTTPException(401, "Login required") from None
        if session["token_expires_at"] > int(time.time()) + 30:
            return token
        data = await app.state.discord.token({
            "client_id": settings.discord_client_id,
            "client_secret": settings.discord_client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        })
        token = str(data.get("access_token", ""))
        refresh = str(data.get("refresh_token", ""))
        if not token or not refresh:
            raise HTTPException(401, "Login required")
        expires = int(time.time()) + int(data.get("expires_in", 3600))
        store.update_tokens(session["session_hash"], cipher.encrypt(token.encode()).decode(),
                            cipher.encrypt(refresh.encode()).decode(), expires)
        return token

    async def guild_access(session: dict, guild_id: str, *, admin: bool):
        guilds = await app.state.discord.guilds(await access_token(session))
        guild = next((g for g in guilds if str(g.get("id")) == guild_id), None)
        if guild is None or (admin and (int(guild.get("permissions", 0)) & ADMINISTRATOR) == 0):
            raise HTTPException(403, "Guild access denied")
        snapshot = store.get_snapshot()
        if snapshot is None or int(time.time()) - snapshot["synced_at"] > SNAPSHOT_FRESH_SECONDS:
            raise HTTPException(503, "Bot state unavailable")
        bot_guild = next((g for g in snapshot.get("guilds", []) if str(g.get("id")) == guild_id), None)
        if bot_guild is None:
            raise HTTPException(404, "Bot is not in this guild")
        return bot_guild

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/v1/status")
    async def public_status(bot: Literal["primary", "secondary"] = "primary"):
        snapshot = (store.get_bot_heartbeat("1563048922199359589")
                    if bot == "secondary" else store.get_snapshot())
        if snapshot is None:
            return {"bot": bot, "online": False, "maintenance": False, "guild_count": 0,
                    "voice_connections": 0, "latency_ms": 0, "started_at": 0,
                    "updated_at": 0}
        status = snapshot.get("bot_status", {})
        fresh = int(time.time()) - snapshot["synced_at"] <= SNAPSHOT_FRESH_SECONDS
        return {
            "bot": bot,
            "online": bool(status.get("online")) and fresh,
            "maintenance": bool(status.get("maintenance", False)) and fresh,
            "guild_count": int(status.get("guild_count", 0)),
            "voice_connections": int(status.get("voice_connections", 0)),
            "latency_ms": round(float(status.get("latency_ms") or 0)),
            "started_at": int(status.get("started_at", 0)),
            "updated_at": snapshot["synced_at"],
        }

    @app.get("/v1/auth/login")
    async def auth_login(request: Request):
        rate_limit("oauth:" + client_ip(request), limit=30, seconds=600)
        state = secrets.token_urlsafe(32)
        store.save_oauth_state(digest(state), int(time.time()) + 600)
        query = urlencode({"client_id": settings.discord_client_id,
                           "redirect_uri": settings.discord_redirect_uri,
                           "response_type": "code", "scope": "identify guilds", "state": state})
        response = RedirectResponse("https://discord.com/oauth2/authorize?" + query)
        response.set_cookie(STATE_COOKIE, state, max_age=600, secure=settings.cookie_secure,
                            httponly=True, samesite="lax", path="/")
        return response

    @app.get("/v1/auth/callback")
    async def auth_callback(request: Request, code: str = "", state: str = ""):
        cookie_state = request.cookies.get(STATE_COOKIE, "")
        if not code or not state or not cookie_state or not hmac.compare_digest(state, cookie_state):
            raise HTTPException(400, "Invalid OAuth state")
        if not store.consume_oauth_state(digest(state)):
            raise HTTPException(400, "Invalid OAuth state")
        data = await app.state.discord.token({
            "client_id": settings.discord_client_id,
            "client_secret": settings.discord_client_secret,
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": settings.discord_redirect_uri,
        })
        token = str(data.get("access_token", ""))
        refresh = str(data.get("refresh_token", ""))
        if not token or not refresh:
            raise HTTPException(401, "Discord authentication failed")
        user = await app.state.discord.user(token)
        user_id = str(user.get("id", ""))
        if not user_id.isdecimal():
            raise HTTPException(401, "Discord authentication failed")
        raw_session = secrets.token_hex(32)
        csrf = csrf_for(raw_session)
        store.save_session(
            session_hash=digest(raw_session), user_id=user_id,
            user={k: user.get(k) for k in ("id", "username", "global_name", "avatar")},
            access_cipher=cipher.encrypt(token.encode()).decode(),
            refresh_cipher=cipher.encrypt(refresh.encode()).decode(),
            token_expires_at=int(time.time()) + int(data.get("expires_in", 3600)),
            csrf_hash=digest(csrf), expires_at=int(time.time()) + SESSION_SECONDS,
        )
        visitor_hash = hmac.new(settings.session_key.encode(),
                                ("visitor:" + user_id).encode(), hashlib.sha256).hexdigest()
        store.register_visitor(visitor_hash)
        response = RedirectResponse(settings.dashboard_url)
        response.delete_cookie(STATE_COOKIE, path="/")
        response.set_cookie(SESSION_COOKIE, raw_session, max_age=SESSION_SECONDS,
                            secure=settings.cookie_secure, httponly=True, samesite="lax", path="/")
        return response

    @app.get("/v1/session")
    async def current_session(request: Request, session: dict = Depends(session_required)):
        return {"user": json.loads(session["user_json"]),
                "csrf_token": csrf_for(request.cookies[SESSION_COOKIE])}

    @app.get("/v1/visitor-count")
    async def visitor_count():
        return {"ok": True, "count": store.visitor_total()}

    annual_catalog_cache: dict[str, Any] = {"expires": 0, "plans": {}}
    annual_catalog_lock = asyncio.Lock()

    @app.get("/v1/billing/catalog")
    async def billing_catalog():
        if not settings.billing_enabled or payment_client is None:
            return {"annual": {}}
        async with annual_catalog_lock:
            if time.monotonic() < annual_catalog_cache["expires"]:
                return {"annual": annual_catalog_cache["plans"]}
            async def fetch(plan):
                price_id = settings.stripe_prices.get(plan + "_year", "")
                if not price_id.startswith("price_"):
                    return plan, None
                try:
                    price = await asyncio.to_thread(payment_client.v1.prices.retrieve, price_id)
                    if hasattr(price, "to_dict"):
                        price = price.to_dict()
                    recurring = price.get("recurring") or {}
                    amount = price.get("unit_amount")
                    if (price.get("active") and price.get("currency") == "jpy"
                            and recurring.get("interval") == "year"
                            and recurring.get("interval_count") == 1
                            and isinstance(amount, int) and amount >= 0):
                        return plan, {"amount": amount, "currency": "jpy"}
                except stripe.error.StripeError:
                    pass
                return plan, None
            rows = await asyncio.gather(*(fetch(plan) for plan in ("light", "premium", "rich", "boost")))
            plans = {plan: price for plan, price in rows if price is not None}
            annual_catalog_cache.update(expires=time.monotonic() + (300 if len(plans) == 4 else 30), plans=plans)
            return {"annual": plans}

    @app.get("/v1/billing/me")
    async def billing_me(session: dict = Depends(session_required)):
        entitlements = billing.entitlements(session["user_id"])
        grant = store.get_active_free_grant(session["user_id"])
        levels = {"free": 0, "light": 1, "premium": 2, "rich": 3, "admin": 4}
        effective = entitlements["plan"]
        if grant and levels.get(grant[0], 0) > levels.get(effective, 0):
            effective = grant[0]
        return {**entitlements,
                "effective_plan": effective,
                "free_grant_plan": grant[0] if grant else None,
                "free_grant_expires_at": grant[1] if grant else None,
                "has_customer": billing.customer_for_user(session["user_id"]) is not None,
                "billing_enabled": settings.billing_enabled,
                "available_plans": [name for name, price in settings.stripe_prices.items()
                                    if price.startswith("price_")]}

    @app.get("/v1/lottery")
    async def get_lottery(session: dict = Depends(session_required)):
        return {**billing.lottery_status(session["user_id"]),
                "effective_plan": billing.entitlements(session["user_id"])["plan"]}

    @app.post("/v1/lottery")
    async def draw_lottery(request: Request, session: dict = Depends(session_required)):
        csrf_required(request, session)
        result = billing.draw_lottery(session["user_id"])
        if not result["already_drawn"] and result["result_plan"] != "free":
            notify_bot(settings)
        return result

    @app.post("/v1/billing/checkout")
    async def billing_checkout(body: CheckoutRequest, request: Request,
                               session: dict = Depends(session_required)):
        csrf_required(request, session)
        if not settings.billing_enabled or payment_client is None:
            raise HTTPException(503, "Billing unavailable")
        user_id = session["user_id"]
        rate_limit("checkout:" + user_id, limit=10, seconds=600)
        if user_id == settings.admin_user_id:
            raise HTTPException(409, "Already has full access")
        if body.plan != "boost" and billing.has_active_plan_subscription(user_id):
            raise HTTPException(409, "Plan already active")
        if body.plan != "boost" and body.quantity != 1:
            raise HTTPException(422, "Invalid quantity")
        price_key = body.plan + ("_year" if body.interval == "year" else "")
        price = settings.stripe_prices.get(price_key, "")
        if not price.startswith("price_"):
            raise HTTPException(503, "Plan unavailable")
        if body.interval == "year" and body.plan not in (await billing_catalog())["annual"]:
            raise HTTPException(503, "Annual plan unavailable")
        kind = "boost" if body.plan == "boost" else "plan"
        customer = billing.customer_for_user(user_id)
        # 決済条件を識別子に含め、変更前のStripeセッションを再試行で使い回さない。
        key_data = ":".join(("annual-plans-v1", user_id, body.plan, body.interval, price, str(body.quantity), customer or "", str(int(time.time()) // 600)))
        attempt_digest = hmac.new(settings.session_key.encode(), key_data.encode(), hashlib.sha256).digest()
        # Stripeは同じ冪等キーでの再試行に同一パラメータを要求する。
        suffix = "".join(string.ascii_lowercase[byte % 26] for byte in attempt_digest[:8])
        idem = "checkout:" + attempt_digest.hex()
        params = {
            "mode": "subscription",
            "allow_promotion_codes": True,
            "line_items": [{"price": price, "quantity": body.quantity}],
            "success_url": settings.dashboard_origin + ("/dashboard/support.html?boost_success=1" if kind == "boost" else "/dashboard/support.html?success=1"),
            "cancel_url": settings.dashboard_origin + "/dashboard/support.html?canceled=1",
            "client_reference_id": user_id,
            "metadata": {"discord_user_id": user_id, "kind": kind},
            "subscription_data": {"metadata": {"discord_user_id": user_id, "kind": kind}},
            "integration_identifier": "yomiage_" + kind + "_" + suffix,
        }
        if kind == "boost":
            params["line_items"][0]["adjustable_quantity"] = {"enabled": True, "minimum": 1, "maximum": 10}
        if customer:
            params["customer"] = customer
        try:
            checkout = await asyncio.to_thread(payment_client.v1.checkout.sessions.create, params,
                                               {"idempotency_key": idem})
        except stripe.error.StripeError:
            raise HTTPException(503, "Stripe temporarily unavailable") from None
        url = checkout.get("url") if isinstance(checkout, dict) else getattr(checkout, "url", None)
        if not isinstance(url, str) or urlparse(url).scheme != "https" or urlparse(url).hostname != "checkout.stripe.com":
            raise HTTPException(503, "Checkout unavailable")
        return {"url": url}

    @app.post("/v1/billing/portal")
    async def billing_portal(request: Request, session: dict = Depends(session_required)):
        csrf_required(request, session)
        rate_limit("portal:" + session["user_id"], limit=10, seconds=600)
        if not settings.billing_enabled or payment_client is None:
            raise HTTPException(503, "Billing unavailable")
        customer = billing.customer_for_user(session["user_id"])
        if not customer:
            raise HTTPException(404, "No billing account")
        try:
            portal = await asyncio.to_thread(payment_client.v1.billing_portal.sessions.create,
                                             {"customer": customer,
                                              "return_url": settings.dashboard_origin + "/dashboard/support.html"})
        except stripe.error.StripeError:
            raise HTTPException(503, "Stripe temporarily unavailable") from None
        url = portal.get("url") if isinstance(portal, dict) else getattr(portal, "url", None)
        if not isinstance(url, str) or urlparse(url).scheme != "https" or urlparse(url).hostname != "billing.stripe.com":
            raise HTTPException(503, "Billing portal unavailable")
        return {"url": url}

    @app.post("/v1/stripe/webhook")
    async def stripe_webhook(request: Request):
        if not settings.billing_enabled or payment_client is None:
            raise HTTPException(503, "Billing unavailable")
        payload = await request.body()
        try:
            stripe.Webhook.construct_event(payload, request.headers.get("stripe-signature", ""),
                                           settings.stripe_webhook_secret)
            event = json.loads(payload)
        except (ValueError, stripe.error.SignatureVerificationError):
            raise HTTPException(400, "Invalid Stripe signature") from None
        event_type = event.get("type")
        if event_type not in SUBSCRIPTION_EVENTS:
            return {"received": True}
        if isinstance(event.get("id"), str) and store.stripe_event_seen(event["id"]):
            return {"received": True}
        obj = ((event.get("data") or {}).get("object") or {})
        sub_id = subscription_id_from_event(event_type, obj)
        if not sub_id:
            raise HTTPException(400, "Missing subscription")
        try:
            if event_type == "customer.subscription.deleted":
                subscription = obj
            else:
                fetched = await asyncio.to_thread(payment_client.v1.subscriptions.retrieve, sub_id)
                if hasattr(fetched, "to_dict"):
                    subscription = fetched.to_dict()
                elif hasattr(fetched, "to_dict_recursive"):
                    subscription = fetched.to_dict_recursive()
                else:
                    subscription = fetched
            changed = billing.apply_event(event, subscription)
        except ValueError:
            raise HTTPException(400, "Invalid Stripe event") from None
        except stripe.error.StripeError:
            raise HTTPException(503, "Stripe temporarily unavailable") from None
        if changed:
            notify_bot(settings)
        return {"received": True}

    @app.post("/v1/topgg/webhook")
    async def topgg_webhook(request: Request):
        if not settings.topgg_webhook_secret:
            raise HTTPException(404, "Not found")
        parts = {}
        for part in request.headers.get("X-Topgg-Signature", "").split(","):
            key, _, value = part.strip().partition("=")
            if key:
                parts[key] = value
        timestamp = parts.get("t", "")
        signature = parts.get("v1", "").lower()
        if not timestamp.isdigit() or len(timestamp) > 12 or abs(int(time.time()) - int(timestamp)) > 300:
            raise HTTPException(401, "Invalid signature")
        payload = await request.body()
        expected = hmac.new(settings.topgg_webhook_secret.encode(),
                            timestamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(401, "Invalid signature")
        try:
            event = json.loads(payload)
        except ValueError:
            raise HTTPException(400, "Invalid event") from None
        if not isinstance(event, dict):
            raise HTTPException(400, "Invalid event")
        if event.get("type") == "webhook.test":
            return {"ok": True, "test": True}
        if event.get("type") != "vote.create":
            return {"ok": True, "ignored": True}
        data = event.get("data")
        if not isinstance(data, dict):
            raise HTTPException(400, "Invalid vote")
        project, voter = data.get("project"), data.get("user")
        if not isinstance(project, dict) or not isinstance(voter, dict):
            raise HTTPException(400, "Invalid vote")
        bot_id = str(project.get("platform_id", ""))
        user_id = str(voter.get("platform_id", ""))
        vote_id = str(data.get("id", ""))
        try:
            expiry = datetime.fromisoformat(str(data.get("expires_at", "")).replace("Z", "+00:00"))
            expires_at = int(expiry.timestamp()) if expiry.tzinfo else 0
        except ValueError:
            expires_at = 0
        if (bot_id != settings.discord_client_id or not user_id.isdecimal() or
            len(user_id) > 20 or not vote_id.isdecimal() or not expires_at):
            raise HTTPException(400, "Invalid vote")
        now = int(time.time())
        expires_at = min(max(expires_at, now + 60), now + DAY_SECONDS)
        with store.connect(write=True) as db:
            current = db.execute("SELECT vote_id FROM topgg_votes WHERE user_id=?", (user_id,)).fetchone()
            changed = current is None or str(current[0]) != vote_id
            if changed:
                db.execute("INSERT INTO topgg_votes VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET vote_id=excluded.vote_id,expires_at=excluded.expires_at",
                           (user_id, vote_id, expires_at))
        if changed:
            notify_bot(settings)
        return {"ok": True}

    def ccfolia_error(code: str, status: int) -> JSONResponse:
        return JSONResponse({"error": code}, status_code=status,
                            headers={"Cache-Control": "no-store"})

    def ccfolia_identity(request: Request):
        if not settings.ccfolia_enabled:
            return None, ccfolia_error("not_found", 404)
        if request.url.query:
            return None, ccfolia_error("query_not_allowed", 400)
        header = request.headers.get("Authorization", "")
        key = (header.removeprefix("Bearer ") if header.startswith("Bearer ")
               else request.headers.get("X-Yomiage-CCFOLIA-Key", ""))
        try:
            rate_limit("ccfolia-ip:" + client_ip(request), limit=120, seconds=60)
        except HTTPException:
            return None, ccfolia_error("rate_limited", 429)
        if not re.fullmatch(r"ccf_[A-Za-z0-9_-]{43}", key):
            return None, ccfolia_error("invalid_key", 401)
        key_hash = digest(key)
        identity = store.ccfolia_identity(key_hash)
        if identity is None:
            if not store.has_snapshot():
                return None, ccfolia_error("status_unavailable", 503)
            return None, ccfolia_error("invalid_key", 401)
        if int(time.time()) - identity["synced_at"] > SNAPSHOT_FRESH_SECONDS:
            return None, ccfolia_error("status_unavailable", 503)
        if not identity["status"].get("enabled"):
            return None, ccfolia_error("disabled", 403)
        return {**identity, "key_hash": key_hash}, None

    @app.get("/v1/ccfolia/status")
    async def ccfolia_status(request: Request):
        identity, error = ccfolia_identity(request)
        if error is not None:
            return error
        state = identity["status"]
        connected = bool(state.get("voice_connected"))
        music_only = bool(state.get("music_only"))
        log_enabled = bool(state.get("log_enabled"))
        readable = log_enabled or (connected and not music_only)
        last_result = state.get("last_result")
        status = ("daily_limit" if last_result == "daily_limit" else
                  "music_only" if music_only else "ready" if connected else "not_in_voice")
        return JSONResponse({"ok": True, "connected": connected,
                             "log_enabled": log_enabled, "server_id": identity["guild_id"],
                             "server_name": state.get("server_name"),
                             "voice_channel_name": state.get("voice_channel_name"),
                             "log_channel_name": state.get("log_channel_name"),
                             "readable": readable, "status": status,
                             "plan": state.get("plan", "free"),
                             "daily_limit_seconds": state.get("daily_limit_seconds"),
                             "daily_used_seconds": state.get("daily_used_seconds", 0),
                             "daily_remaining_seconds": state.get("daily_remaining_seconds"),
                             "last_result": last_result},
                            headers={"Cache-Control": "no-store"})

    @app.post("/v1/ccfolia/message")
    async def ccfolia_message(request: Request):
        identity, error = ccfolia_identity(request)
        if error is not None:
            return error
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return ccfolia_error("json_required", 415)
        try:
            rate_limit("ccfolia-key:" + identity["key_hash"], limit=30, seconds=60)
        except HTTPException:
            return ccfolia_error("rate_limited", 429)
        try:
            payload = CCFoliaMessage.model_validate_json(await request.body())
        except (ValidationError, ValueError):
            return ccfolia_error("invalid_message", 400)
        state = identity["status"]
        if not state.get("log_enabled") and not state.get("voice_connected"):
            return ccfolia_error("not_in_voice", 409)
        if not state.get("log_enabled") and state.get("music_only"):
            return ccfolia_error("music_only", 409)
        try:
            _, inserted = store.enqueue_ccfolia(identity["guild_id"], identity["key_hash"],
                                                 payload.model_dump(), payload.event_id)
        except RuntimeError:
            return ccfolia_error("queue_full", 429)
        if inserted:
            notify_bot(settings)
        return JSONResponse({"status": "queued" if inserted else "duplicate"},
                            status_code=202 if inserted else 200,
                            headers={"Cache-Control": "no-store"})

    @app.post("/v1/auth/logout")
    async def logout(request: Request, session: dict = Depends(session_required)):
        # ログアウトはOriginでCSRFを防ぐため、CSRFトークンは要求しない。
        origin_required(request)
        store.delete_session(session["session_hash"])
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/v1/guilds")
    async def list_guilds(session: dict = Depends(session_required)):
        guilds = await app.state.discord.guilds(await access_token(session))
        snapshot = store.get_snapshot() or {"guilds": []}
        joined = {str(g.get("id")) for g in snapshot.get("guilds", [])}
        return {"guilds": [
            {"id": str(g.get("id")), "name": str(g.get("name", "")),
             "icon": g.get("icon"), "manageable": bool(int(g.get("permissions", 0)) & ADMINISTRATOR),
             "bot_present": str(g.get("id")) in joined,
             "invite_url": "https://discord.com/oauth2/authorize?" + urlencode({
                 "client_id": settings.discord_client_id,
                 "permissions": "3148864",
                 "scope": "bot applications.commands",
                 "guild_id": str(g.get("id")),
                 "disable_guild_select": "true",
             })}
            for g in guilds if str(g.get("id", "")).isdecimal()
        ], "bot_status": snapshot.get("bot_status", {}), "synced_at": snapshot.get("synced_at", 0)}

    @app.get("/v1/admin/performance")
    async def admin_performance(hours: int = Query(24, ge=1, le=24 * 366),
                                machine_id: str | None = Query(None, max_length=100),
                                start: int | None = Query(None, ge=0),
                                end: int | None = Query(None, ge=0),
                                week: int | None = Query(None, ge=0),
                                elapsed: bool = False,
                                trend_weeks: int | None = Query(None, ge=4, le=12),
                                report_week: int | None = Query(None, ge=0),
                                export: Literal["json", "csv"] | None = None,
                                session: dict = Depends(session_required)):
        # This is an operator-wide view, unlike per-guild settings pages.
        if str(session["user_id"]) != str(settings.admin_user_id):
            raise HTTPException(403, "Administrator access required")
        until = min(end or int(time.time()), int(time.time()))
        since = start if start is not None else until - hours * 3600
        if until <= since or until - since > 366 * 86400:
            raise HTTPException(422, "Period must be positive and at most 366 days")
        if week is not None and week > time.time():
            raise HTTPException(422, "Future week is unavailable")
        if report_week is not None:
            if not machine_id:
                raise HTTPException(422, "Select an instance for archived reports")
            data = await asyncio.to_thread(performance_stats.report, store, machine_id, report_week)
            if data is None:
                raise HTTPException(404, "Report not found")
        elif week is not None:
            data = await asyncio.to_thread(performance_stats.weekly, store, week, machine_id, elapsed)
        else:
            data = await asyncio.to_thread(performance_stats.query, store, since, until, machine_id)
        if trend_weeks and trend_weeks not in (4, 12):
            raise HTTPException(422, "Trend must be 4 or 12 weeks")
        if trend_weeks:
            trend_end = performance_stats.week_start(int(time.time())) + 604800
            trend_start = trend_end - trend_weeks * 604800
            data['trend'] = await asyncio.to_thread(performance_stats.query, store, trend_start, trend_end,
                                                    machine_id, 604800)
        if export == "csv":
            return Response(performance_stats.export_csv(data), media_type="text/csv",
                            headers={"Content-Disposition": 'attachment; filename="performance.csv"'})
        if export == "json":
            return JSONResponse(data, headers={"Content-Disposition": 'attachment; filename="performance.json"'})
        # Preserve the original response fields, using bounded aggregate points.
        data['history'] = [{
            "machine_id": point['machine_id'], "recorded_at": point['recorded_at'],
            "cpu_percent": (point['metrics'].get('cpu_percent') or {}).get('mean'),
            "memory_used_percent": (point['metrics'].get('memory_used_percent') or {}).get('mean'),
            "bot": {name[4:]: value['mean'] for name, value in point['metrics'].items()
                    if name.startswith('bot.') and value is not None}
        } for point in data['series']]
        data['peak_voice_connections'] = await asyncio.to_thread(store.performance_peak_voice_connections)
        snapshot = await asyncio.to_thread(store.get_snapshot) or {}
        data.update(current=snapshot.get("performance"), current_instances=await asyncio.to_thread(store.performance_current), synced_at=snapshot.get("synced_at"),
                    reports=await asyncio.to_thread(performance_stats.reports, store, machine_id),
                    machines=await asyncio.to_thread(store.performance_machines))
        return data

    @app.get("/v1/guilds/{guild_id}")
    async def get_guild(guild_id: str, session: dict = Depends(session_required)):
        if not guild_id.isdecimal():
            raise HTTPException(404, "Guild not found")
        guild = await guild_access(session, guild_id, admin=True)
        public_guild = {key: value for key, value in guild.items()
                        if key not in {"user_voice_settings", "user_dictionary"}}
        if "ccfolia_status" in public_guild:
            public_guild["ccfolia_status"] = {
                key: value for key, value in public_guild["ccfolia_status"].items()
                if key != "key_hash"
            }
        return {"guild": public_guild,
                "radio_stations": (store.get_snapshot() or {}).get("radio_stations", [])}

    @app.get("/v1/guilds/{guild_id}/personal")
    async def get_personal(guild_id: str, session: dict = Depends(session_required)):
        if not guild_id.isdecimal():
            raise HTTPException(404, "Guild not found")
        guild = await guild_access(session, guild_id, admin=False)
        user_id = session["user_id"]
        return {"guild": {
            "id": guild_id, "name": guild.get("name", ""),
            "icon_url": guild.get("icon_url"), "speakers": guild.get("speakers", []),
            "settings": {key: (guild.get("settings") or {}).get(key)
                         for key in ("speaker", "speed", "pitch")},
        }, "voice_settings": (guild.get("user_voice_settings") or {}).get(user_id, {}),
            "dictionary": (guild.get("user_dictionary") or {}).get(user_id, [])}

    @app.get("/v1/guilds/{guild_id}/boost")
    async def get_boost(guild_id: str, session: dict = Depends(session_required)):
        await guild_access(session, guild_id, admin=True)
        return billing.boost_status(session["user_id"], guild_id)

    @app.post("/v1/guilds/{guild_id}/boost")
    async def set_boost(guild_id: str, body: BoostRequest, request: Request,
                        session: dict = Depends(session_required)):
        csrf_required(request, session)
        await guild_access(session, guild_id, admin=True)
        rate_limit("boost:" + session["user_id"], limit=20, seconds=60)
        try:
            changed = billing.set_boost_assignment(session["user_id"], guild_id, body.enabled)
        except ValueError:
            raise HTTPException(409, "BOOST limit reached") from None
        if changed:
            try:
                store.enqueue(guild_id, "announce_server_boost", {"requester_id": int(session["user_id"])})
            except RuntimeError:
                # 通知キューが満杯でも、保存済みの割り当てはBotの定期照合で届く。
                pass
            notify_bot(settings)
        return {**billing.boost_status(session["user_id"], guild_id), "changed": changed}

    @app.post("/v1/assets", status_code=201)
    async def upload_asset(request: Request,
                           guild_id: str = Query(pattern=r"^[0-9]{1,20}$"),
                           purpose: str = Query(pattern=r"^(trigger|join|chime)$"),
                           extension: str = Query(pattern=r"^(wav|mp3|m4a|aac|ogg|flac|opus)$"),
                           session: dict = Depends(session_required)):
        csrf_required(request, session)
        await guild_access(session, guild_id, admin=True)
        if purpose in {"join", "chime"} and extension != "mp3":
            raise HTTPException(422, "MP3 is required")
        if purpose == "join" and billing.entitlements(session["user_id"])["plan"] not in {"premium", "rich", "admin"}:
            raise HTTPException(403, "Premium plan required")
        data = await request.body()
        if not 0 < len(data) <= 10 * 1024 * 1024 or not audio_signature_ok(extension, data):
            raise HTTPException(422, "Invalid audio file")
        rate_limit("asset:" + session["user_id"], limit=20, seconds=3600)
        asset_id = secrets.token_hex(16)
        directory = settings.asset_dir or settings.db_path.parent / "assets"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / f"{asset_id}.{extension}"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
                temporary = file.name
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            try:
                valid_audio = await asyncio.to_thread(audio_decodes, temporary)
            except FileNotFoundError:
                raise HTTPException(503, "Audio validation unavailable") from None
            if not valid_audio:
                raise HTTPException(422, "Invalid audio file")
            os.replace(temporary, target)
            temporary = None
            store.register_asset(asset_id, session["user_id"], guild_id, purpose,
                                 "." + extension, len(data))
        except Exception:
            target.unlink(missing_ok=True)
            raise
        finally:
            if temporary is not None:
                os.unlink(temporary)
        return {"id": asset_id, "extension": "." + extension}

    @app.post("/v1/commands", status_code=202)
    async def create_command(command: CommandRequest, request: Request,
                             session: dict = Depends(session_required)):
        csrf_required(request, session)
        rate_limit("command:" + session["user_id"], limit=120, seconds=60)
        admin = command.action not in USER_ACTIONS
        guild = await guild_access(session, command.guild_id, admin=admin)
        user_id = session["user_id"]
        payload = _prepare_command_payload(command, guild, user_id, billing, store)
        try:
            command_id = store.enqueue(command.guild_id, command.action, payload)
        except RuntimeError:
            raise HTTPException(503, "Setting queue unavailable") from None
        notify_bot(settings)
        return {"id": command_id, "status": "pending"}

    @app.get("/v1/commands/{command_id}")
    async def command_status(command_id: str, session: dict = Depends(session_required)):
        record = store.get_command(command_id)
        if not record:
            raise HTTPException(404, "Command not found")
        if record["action"] in PERSONAL_ACTIONS and record.pop("requester_id") != session["user_id"]:
            raise HTTPException(403, "Command access denied")
        record.pop("requester_id", None)
        await guild_access(session, record["guild_id"], admin=record["action"] not in USER_ACTIONS)
        return record

    @app.post("/v1/bot/commands/claim", dependencies=[Depends(bot_required)])
    async def claim_commands():
        return {"commands": store.claim()}

    @app.post("/v1/bot/commands/ack", dependencies=[Depends(bot_required)])
    async def acknowledge(body: AckRequest):
        if not store.ack(body.command_id, body.success, body.message):
            raise HTTPException(404, "Command not found")
        return {"ok": True}

    @app.post("/v1/bot/ccfolia/claim", dependencies=[Depends(bot_required)])
    async def claim_ccfolia():
        return {"events": store.claim_ccfolia()}

    @app.post("/v1/bot/ccfolia/ack", dependencies=[Depends(bot_required)])
    async def acknowledge_ccfolia(body: dict[str, str]):
        event_id = body.get("event_id", "")
        result = body.get("result", "")
        if not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", event_id) or not re.fullmatch(r"[a-z_]{1,100}", result):
            raise HTTPException(422, "Invalid acknowledgement")
        if not store.ack_ccfolia(event_id, result):
            raise HTTPException(404, "Event not found")
        return {"ok": True}

    @app.post("/v1/bot/boost", dependencies=[Depends(bot_required)])
    async def bot_boost(body: BotBoostRequest):
        if body.action != "status":
            try:
                changed = billing.set_boost_assignment(
                    body.user_id, body.guild_id, body.action == "assign")
            except ValueError:
                raise HTTPException(409, "BOOST limit reached") from None
            if changed:
                notify_bot(settings)
        status = billing.boost_status(body.user_id, body.guild_id)
        plan = billing.entitlements(body.user_id)["plan"]
        return {"ok": True, "assigned": status["enabled"],
                "active": status["active"], "used_slots": status["assigned_count"],
                "slot_limit": status["limit"],
                "can_assign": status["enabled"] or status["limit"] is None
                or status["assigned_count"] < status["limit"],
                "plan_name": {"free": "Free", "light": "LITE", "premium": "Premium",
                              "rich": "Rich", "admin": "管理者"}.get(plan, "Free")}

    @app.post("/v1/bot/status", dependencies=[Depends(bot_required)])
    async def bot_heartbeat(body: BotHeartbeatRequest):
        await asyncio.to_thread(store.put_bot_heartbeat, body.application_id,
                                body.model_dump(exclude={"application_id"}))
        return {"ok": True}

    @app.post("/v1/bot/free-grants", dependencies=[Depends(bot_required)])
    async def bot_free_grants(body: BotFreeGrantSnapshot):
        try:
            store.replace_free_grants(body.application_id, body.grants)
        except ValueError:
            raise HTTPException(422, "Invalid free plan grants") from None
        return {"ok": True}

    @app.post("/v1/bot/snapshot", dependencies=[Depends(bot_required)])
    async def bot_snapshot(body: SnapshotRequest):
        # A full snapshot can be several MB and performs multiple SQLite writes.
        # Keep that synchronous work off the server's event loop.
        await asyncio.to_thread(store.put_snapshot, body.model_dump())
        return {"ok": True}

    @app.get("/v1/bot/entitlements", dependencies=[Depends(bot_required)])
    async def bot_entitlements():
        if not settings.billing_enabled:
            raise HTTPException(503, "Billing unavailable")
        return {"entitlements": billing.active_plan_map(),
                "server_boosts": billing.active_boost_map(),
                "voter_priorities": billing.active_voter_map()}

    @app.get("/v1/bot/congestion-policy", dependencies=[Depends(bot_required)])
    async def bot_congestion_policy():
        try:
            return await asyncio.to_thread(congestion.read, store)
        except (ValueError, json.JSONDecodeError):
            raise HTTPException(503, "Congestion policy unavailable") from None

    @app.get("/v1/bot/congestion-history", dependencies=[Depends(bot_required)])
    async def bot_congestion_history():
        try:
            return {"items": await asyncio.to_thread(congestion.recent_history, store)}
        except ValueError:
            raise HTTPException(503, "Congestion history unavailable") from None

    @app.post("/v1/bot/congestion-policy", dependencies=[Depends(bot_required)])
    async def update_bot_congestion_policy(body: dict):
        actor_id = str(body.get("actor_id", ""))
        if not settings.admin_user_id or actor_id != settings.admin_user_id:
            raise HTTPException(403, "Bot administrator required")
        policy = body.get("policy")
        if isinstance(policy, dict) and policy.get("mode") == "ACTIVE":
            raise HTTPException(422, "This operating mode is not available yet")
        try:
            return await asyncio.to_thread(
                congestion.update, store, policy,
                expected_revision=body.get("expected_revision"), actor_id=actor_id,
            )
        except ValueError as error:
            raise HTTPException(409 if "別の管理者" in str(error) else 422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/enqueue", dependencies=[Depends(bot_required)])
    async def enqueue_congestion_waiter(body: dict):
        try:
            policy = (await asyncio.to_thread(congestion.read, store))["policy"]
            if policy["mode"] != "ACTIVE" or policy["emergency_stop"] or not policy["queue_enabled"]:
                raise HTTPException(409, "The active waiting queue is disabled")
            return await asyncio.to_thread(
                congestion.enqueue, store,
                guild_id=str(body.get("guild_id", "")),
                channel_id=str(body.get("channel_id", "")),
                user_id=str(body.get("user_id", "")),
                machine_id=body.get("machine_id"),
                plan=body.get("plan"),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/status", dependencies=[Depends(bot_required)])
    async def congestion_waiter_status(body: dict):
        try:
            status = await asyncio.to_thread(
                congestion.waiter_status, store, str(body.get("request_id", "")),
                guild_id=str(body.get("guild_id", "")),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        if status is None:
            raise HTTPException(404, "Waiting request not found")
        return status

    @app.post("/v1/bot/congestion-waiters/for-user", dependencies=[Depends(bot_required)])
    async def congestion_waiter_for_user(body: dict):
        try:
            item = await asyncio.to_thread(
                congestion.waiter_for_user, store,
                machine_id=str(body.get("machine_id", "")),
                guild_id=str(body.get("guild_id", "")),
                user_id=str(body.get("user_id", "")),
            )
            return {"request": item}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.get("/v1/bot/congestion-waiters/admin-list", dependencies=[Depends(bot_required)])
    async def congestion_waiter_admin_list():
        return {"items": await asyncio.to_thread(congestion.list_waiters, store)}

    @app.post("/v1/bot/congestion-waiters/admin-cancel", dependencies=[Depends(bot_required)])
    async def congestion_waiter_admin_cancel(body: dict):
        actor_id = str(body.get("actor_id", ""))
        if not settings.admin_user_id or actor_id != settings.admin_user_id:
            raise HTTPException(403, "Bot administrator required")
        try:
            cancelled = await asyncio.to_thread(
                congestion.cancel_waiter, store, str(body.get("request_id", "")),
                reason="管理者が解除", actor_id=actor_id,
            )
            return {"cancelled": cancelled}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/cancel", dependencies=[Depends(bot_required)])
    async def cancel_congestion_waiter(body: dict):
        request_id = str(body.get("request_id", ""))
        guild_id = str(body.get("guild_id", ""))
        reason = str(body.get("reason", ""))
        try:
            status = await asyncio.to_thread(congestion.waiter_status, store, request_id, guild_id=guild_id)
            if status is None:
                raise HTTPException(404, "Waiting request not found")
            cancelled = await asyncio.to_thread(congestion.cancel_waiter, store, request_id, reason=reason)
            return {"cancelled": cancelled}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/claim", dependencies=[Depends(bot_required)])
    async def claim_congestion_waiter(body: dict):
        try:
            policy = (await asyncio.to_thread(congestion.read, store))["policy"]
            if policy["mode"] != "ACTIVE" or policy["emergency_stop"] or not policy["queue_enabled"]:
                return {"request": None}
            request = await asyncio.to_thread(
                congestion.claim_next, store, machine_id=str(body.get("machine_id", "")),
            )
            return {"request": request}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/finish", dependencies=[Depends(bot_required)])
    async def finish_congestion_waiter(body: dict):
        if type(body.get("success")) is not bool or type(body.get("lease_until")) is not int:
            raise HTTPException(422, "Invalid claim result")
        finished = await asyncio.to_thread(
            congestion.finish_claim, store, str(body.get("request_id", "")),
            machine_id=str(body.get("machine_id", "")),
            lease_until=body["lease_until"], success=body["success"],
        )
        return {"finished": finished}

    @app.post("/v1/bot/congestion-waiters/counts", dependencies=[Depends(bot_required)])
    async def congestion_waiter_counts(body: dict):
        try:
            return await asyncio.to_thread(
                congestion.active_waiter_counts, store, machine_id=str(body.get("machine_id", "")),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-waiters/plan", dependencies=[Depends(bot_required)])
    async def refresh_congestion_waiter_plan(body: dict):
        try:
            status = await asyncio.to_thread(
                congestion.refresh_waiter_plan, store, str(body.get("request_id", "")),
                guild_id=str(body.get("guild_id", "")), plan=body.get("plan"),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        if status is None:
            raise HTTPException(404, "Waiting request not found")
        return status

    @app.post("/v1/bot/congestion-slots/reserve", dependencies=[Depends(bot_required)])
    async def reserve_congestion_slot(body: dict):
        try:
            return await asyncio.to_thread(
                congestion.reserve_slot, store,
                guild_id=str(body.get("guild_id", "")),
                channel_id=str(body.get("channel_id", "")),
                machine_id=str(body.get("machine_id", "")),
                request_id=body.get("request_id"),
                user_id=str(body["user_id"]) if body.get("user_id") is not None else None,
                plan=body.get("plan"),
            )
        except ValueError as error:
            raise HTTPException(409 if "既に確保" in str(error) else 422, str(error)) from None

    @app.post("/v1/bot/congestion-slots/renew", dependencies=[Depends(bot_required)])
    async def renew_congestion_slot(body: dict):
        try:
            renewed = await asyncio.to_thread(
                congestion.renew_slot, store,
                guild_id=str(body.get("guild_id", "")),
                token=str(body.get("token", "")),
                connected=body.get("connected"),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {"renewed": renewed}

    @app.post("/v1/bot/congestion-slots/release", dependencies=[Depends(bot_required)])
    async def release_congestion_slot(body: dict):
        try:
            released = await asyncio.to_thread(
                congestion.release_slot, store,
                guild_id=str(body.get("guild_id", "")),
                token=str(body.get("token", "")),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {"released": released}

    @app.post("/v1/bot/congestion-slots/sync", dependencies=[Depends(bot_required)])
    async def sync_congestion_slots(body: dict):
        try:
            return await asyncio.to_thread(
                congestion.sync_instance, store,
                machine_id=str(body.get("machine_id", "")),
                connections=body.get("connections"),
                state=str(body.get("state", "UNKNOWN")),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-dry-run", dependencies=[Depends(bot_required)])
    async def congestion_dry_run(body: dict):
        try:
            return await asyncio.to_thread(
                congestion.simulate_request, store,
                machine_id=str(body.get("machine_id", "")),
                guild_id=str(body.get("guild_id", "")),
                user_id=str(body.get("user_id", "")),
                plan=str(body.get("plan", "")),
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.get("/v1/bot/congestion-dry-run/stats", dependencies=[Depends(bot_required)])
    async def congestion_dry_run_stats():
        return await asyncio.to_thread(congestion.dry_run_stats, store)

    @app.get("/v1/bot/congestion-instances", dependencies=[Depends(bot_required)])
    async def congestion_instances():
        return {"instances": await asyncio.to_thread(congestion.list_instances, store)}

    @app.post("/v1/bot/congestion-rotation/actions", dependencies=[Depends(bot_required)])
    async def congestion_rotation_actions(body: dict):
        try:
            items = await asyncio.to_thread(
                congestion.rotation_actions, store,
                machine_id=str(body.get("machine_id", "")),
            )
            return {"actions": items}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-rotation/notice", dependencies=[Depends(bot_required)])
    async def congestion_rotation_notice(body: dict):
        try:
            await asyncio.to_thread(
                congestion.record_rotation_notice, store,
                token=str(body.get("token", "")), minutes=body.get("minutes"),
                delivered=body.get("delivered"),
            )
            return {"ok": True}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/congestion-rotation/cut", dependencies=[Depends(bot_required)])
    async def congestion_rotation_cut(body: dict):
        try:
            authorized = await asyncio.to_thread(
                congestion.authorize_rotation_cut, store,
                token=str(body.get("token", "")),
                machine_id=str(body.get("machine_id", "")),
            )
            return {"authorized": authorized}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.post("/v1/bot/db", dependencies=[Depends(bot_required)])
    async def bot_database_call(body: dict):
        if settings.bot_notify_socket is None:
            raise HTTPException(503, "Shared settings database unavailable")
        try:
            transport = httpx.AsyncHTTPTransport(
                uds=str(settings.bot_notify_socket.with_name("settings.sock"))
            )
            async with httpx.AsyncClient(transport=transport, timeout=6) as client:
                response = await client.post("http://settings/db", json=body)
                result = response.json()
                if response.status_code == 422:
                    raise HTTPException(422, result.get("error", "Invalid database request"))
                response.raise_for_status()
                return result
        except (httpx.RequestError, ValueError):
            raise HTTPException(503, "Shared settings database unavailable") from None

    @app.get("/v1/bot/assets/{asset_id}", dependencies=[Depends(bot_required)])
    async def bot_asset(asset_id: str):
        if len(asset_id) != 32 or any(c not in "0123456789abcdef" for c in asset_id):
            raise HTTPException(404, "Asset not found")
        asset = store.get_asset(asset_id)
        if asset is None:
            raise HTTPException(404, "Asset not found")
        directory = settings.asset_dir or settings.db_path.parent / "assets"
        path = directory / (asset_id + asset["extension"])
        if not path.is_file():
            raise HTTPException(404, "Asset not found")
        return FileResponse(path, media_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})

    return app
