"""Authenticated external input adapter. Synthesis belongs to VoiceService."""
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiohttp import web

logger = logging.getLogger(__name__)
SETTINGS = web.RequestKey("ccfolia", dict)
KEY = re.compile(r"ccf_[A-Za-z0-9_-]{43}\Z")
EVENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
PLAN_DAILY_LIMIT_MILLISECONDS = {
    'free': 1 * 60 * 60 * 1000,
    'light': 3 * 60 * 60 * 1000,
    'premium': 5 * 60 * 60 * 1000,
    'rich': None,
    'admin': None,
}
JST = ZoneInfo("Asia/Tokyo")
DICE_EFFECT_TRIGGERS = {
    'critical': '__ccfolia_critical__',
    'fumble': '__ccfolia_fumble__',
}


def daily_limit_milliseconds(plan):
    return PLAN_DAILY_LIMIT_MILLISECONDS.get(
        str(plan or 'free').lower(), PLAN_DAILY_LIMIT_MILLISECONDS['free']
    )


def valid_text(value, limit):
    return (isinstance(value, str) and 0 < len(value.strip()) <= limit
            and len(value) <= limit
            and not any((unicodedata.category(c) == "Cc" and c not in "\n\t") or 0xD800 <= ord(c) <= 0xDFFF for c in value))


class RateLimit:
    def __init__(self, count, seconds, capacity=4096):
        self.count, self.seconds, self.capacity = count, seconds, capacity
        self.entries = OrderedDict()

    def allow(self, key):
        now = time.monotonic()
        start, used = self.entries.pop(key, (now, 0))
        if now - start >= self.seconds:
            start, used = now, 0
        self.entries[key] = (start, used + 1)
        while len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        return used < self.count


class CCFoliaService:
    def __init__(self, bot, database, voice, normalize, *, blocked=lambda _: False,
                 log_message=None, plan_access=None):
        self.bot, self.db, self.voice, self.normalize = bot, database, voice, normalize
        self.blocked = blocked
        self.log_message = log_message
        self.plan_access = plan_access
        self.ip_limit = RateLimit(120, 60)
        self.guild_limit = RateLimit(30, 60)
        self.global_limit = RateLimit(600, 60)
        self.seen = OrderedDict()
        self.runner = None
        self.results = {}
        self.app = web.Application(client_max_size=8192, middlewares=[self.guard])
        self.app.router.add_get('/api/ccfolia/status', self.status)
        self.app.router.add_post('/api/ccfolia/message', self.message)

    @web.middleware
    async def guard(self, request, handler):
        # リクエスト本文・Authorization・攻撃者が制御できる例外文はログに残さない。
        if not self.ip_limit.allow(request.remote):
            return self.error('rate_limited', 429)
        if request.query_string:
            return self.error('query_not_allowed', 400)
        authorization = request.headers.get('Authorization', '')
        key = authorization.removeprefix('Bearer ')
        if not authorization.startswith('Bearer ') or not KEY.fullmatch(key):
            return self.error('invalid_key', 401)
        try:
            settings = self.db.authenticate_ccfolia_key(key)
            if settings is None:
                return self.error('invalid_key', 401)
            if not settings['enabled']:
                return self.error('disabled', 403)
            # 認証失敗や拒否対象の要求で、共有レート制限を消費させない。
            if not self.global_limit.allow('all'):
                return self.error('rate_limited', 429)
            request[SETTINGS] = settings
            return await handler(request)
        except web.HTTPRequestEntityTooLarge:
            return self.error('request_too_large', 413)
        except Exception:
            logger.error('CCFOLIA request failed (details suppressed)')
            return self.error('internal_error', 500)

    @staticmethod
    def error(code, status):
        return web.json_response({'error': code}, status=status,
                                 headers={'Cache-Control': 'no-store'})

    def guild(self, request):
        return self.bot.get_guild(request[SETTINGS]['guild_id'])

    def daily_limit(self, settings, guild=None):
        owner_user_id = settings.get('owner_user_id') or getattr(guild, 'owner_id', None)
        plan = (
            self.plan_access.plan_for(owner_user_id)
            if self.plan_access is not None else 'free'
        )
        return plan, daily_limit_milliseconds(plan)

    async def status(self, request):
        guild = self.guild(request)
        connected = bool(guild and guild.voice_client and guild.voice_client.is_connected())
        log_enabled = bool(guild and request[SETTINGS].get('log_channel_id'))
        music_only = bool(guild and self.blocked(guild.id))
        voice_channel = getattr(getattr(guild, 'voice_client', None), 'channel', None)
        log_channel = (guild.get_channel(int(request[SETTINGS]['log_channel_id']))
                       if guild and hasattr(guild, 'get_channel')
                       and request[SETTINGS].get('log_channel_id') else None)
        usage_date = datetime.now(JST).date().isoformat()
        used_ms = self.db.get_ccfolia_daily_usage(request[SETTINGS]['guild_id'], usage_date)
        plan, limit_ms = self.daily_limit(request[SETTINGS], guild)
        last_result = self.results.get(request[SETTINGS]['guild_id'])
        status = ('daily_limit' if last_result == 'daily_limit' else
                  'music_only' if music_only else
                  'ready' if connected else 'not_in_voice')
        return web.json_response({'ok': True, 'connected': connected,
                                  'log_enabled': log_enabled,
                                  'server_id': str(guild.id) if guild else str(request[SETTINGS]['guild_id']),
                                  'server_name': getattr(guild, 'name', None),
                                  'voice_channel_name': getattr(voice_channel, 'name', None),
                                  'log_channel_name': getattr(log_channel, 'name', None),
                                  'readable': log_enabled or (connected and not music_only),
                                  'status': status,
                                  'plan': plan,
                                  'daily_limit_seconds': None if limit_ms is None else limit_ms // 1000,
                                  'daily_used_seconds': used_ms // 1000,
                                  'daily_remaining_seconds': None if limit_ms is None else max(0, limit_ms - used_ms) // 1000,
                                  'last_result': last_result},
                                 headers={'Cache-Control': 'no-store'})

    async def message(self, request):
        guild_id = request[SETTINGS]['guild_id']
        if not self.guild_limit.allow(guild_id):
            return self.error('rate_limited', 429)
        if request.content_type != 'application/json':
            return self.error('json_required', 415)
        try:
            data = await request.json()
        except (ValueError, UnicodeError):
            return self.error('invalid_json', 400)
        if (not isinstance(data, dict) or set(data) - {'character', 'message', 'event_id', 'portrait_url', 'message_type', 'dice_outcome'}
                or not valid_text(data.get('character'), 100)
                or not valid_text(data.get('message'), 1000)):
            return self.error('invalid_message', 400)
        message_type = data.get('message_type', 'chat')
        dice_outcome = data.get('dice_outcome')
        if (not isinstance(message_type, str) or message_type not in {'chat', 'dice'}
                or (dice_outcome is not None and (
                    not isinstance(dice_outcome, str)
                    or dice_outcome not in {'critical', 'fumble'}))
                or (message_type != 'dice' and dice_outcome is not None)):
            return self.error('invalid_message', 400)
        portrait_url = data.get('portrait_url')
        if portrait_url is not None:
            if not isinstance(portrait_url, str) or len(portrait_url) > 2048:
                return self.error('invalid_message', 400)
            try:
                portrait_parts = urlsplit(portrait_url)
                portrait_host = portrait_parts.hostname
            except ValueError:
                return self.error('invalid_message', 400)
            if (portrait_parts.scheme != 'https' or not portrait_host
                    or portrait_parts.username or portrait_parts.password):
                return self.error('invalid_message', 400)
        event_id = data.get('event_id')
        if event_id is not None and (not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id)):
            return self.error('invalid_event_id', 400)
        guild = self.guild(request)
        if not guild:
            return self.error('guild_unavailable', 409)
        now = time.monotonic()
        while self.seen and next(iter(self.seen.values()))[0] < now - 3600:
            self.seen.popitem(last=False)
        identity = (guild_id, event_id)
        previous = self.seen.get(identity) if event_id is not None else None
        speech_retry = previous is not None and previous[1] == 'logged_pending'
        if previous is not None and not speech_retry:
            return web.json_response({'status': 'duplicate'})
        speaker = self.db.ccfolia_character_speaker(guild_id, data['character'].strip())
        text = self.normalize(data['message'].strip(), guild_id=guild_id)
        if event_id is not None and previous is None:
            # ログ送信は安全に再実行できないため、送信前にイベントを予約する。
            self.seen[identity] = (now, 'processing')
            while len(self.seen) > 10000:
                self.seen.popitem(last=False)

        def discard_unhandled():
            if event_id is not None and not logged:
                self.seen.pop(identity, None)

        logged = speech_retry
        if not speech_retry and self.log_message is not None and request[SETTINGS].get('log_channel_id'):
            try:
                logged = bool(await self.log_message(
                    guild, data['character'].strip(), data['message'].strip(), portrait_url,
                    request[SETTINGS]['log_channel_id'],
                ))
            except Exception:
                if event_id is not None:
                    self.seen.pop(identity, None)
                raise
        if not guild.voice_client or not guild.voice_client.is_connected():
            if logged:
                if event_id is not None:
                    self.seen[identity] = (now, 'completed')
                return web.json_response({'status': 'logged'}, status=202)
            discard_unhandled()
            return self.error('not_in_voice', 409)
        if self.blocked(guild_id):
            if logged:
                if event_id is not None:
                    self.seen[identity] = (now, 'completed')
                return web.json_response({'status': 'logged'}, status=202)
            discard_unhandled()
            return self.error('music_only', 409)
        def completed(result):
            self.results[guild_id] = result

        usage_reservation = {'date': None}

        def reserve_usage(duration_ms):
            _, limit_ms = self.daily_limit(request[SETTINGS], guild)
            if limit_ms is None:
                return True
            usage_date = datetime.now(JST).date().isoformat()
            accepted, _ = self.db.reserve_ccfolia_usage(
                guild_id, usage_date, duration_ms,
                limit_milliseconds=limit_ms,
            )
            if accepted:
                usage_reservation['date'] = usage_date
            return accepted

        def rollback_usage(duration_ms):
            usage_date = usage_reservation['date']
            if usage_date is not None:
                self.db.release_ccfolia_usage(guild_id, usage_date, duration_ms)
                usage_reservation['date'] = None

        try:
            scheduled = self.voice.schedule(
                guild, text, speaker=speaker, engine='voicevox',
                on_result=completed, before_enqueue=reserve_usage,
                rollback_enqueue=rollback_usage,
                intro_audio_path=self.db.get_wav_trigger(
                    guild_id, DICE_EFFECT_TRIGGERS[dice_outcome]
                ) if dice_outcome else None,
            )
        except Exception:
            if event_id is not None:
                if logged:
                    self.seen[identity] = (now, 'logged_pending')
                else:
                    self.seen.pop(identity, None)
            raise
        if not scheduled:
            if event_id is not None and logged:
                self.seen[identity] = (now, 'logged_pending')
            else:
                discard_unhandled()
            return self.error('queue_full', 429)
        if event_id is not None:
            self.seen[identity] = (now, 'completed')
        # 共有キューへの登録完了を示す。再生完了を保証するものではない。
        return web.json_response(
            {'status': 'queued_and_logged' if logged else 'queued'}, status=202
        )

    async def start(self, host, port):
        if self.runner is not None:
            return
        runner = web.AppRunner(self.app, access_log=None)
        try:
            await runner.setup()
            await web.TCPSite(runner, host, port).start()
        except Exception:
            await runner.cleanup()
            logger.error('CCFOLIA API could not start; bot continues')
            return
        self.runner = runner
        logger.info('CCFOLIA API started')

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
