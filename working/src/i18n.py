"""Catalog-backed Discord UI text. Speech and user-supplied values stay untouched.

UIString carries a bot-authored template until the Discord send boundary, where
its audience is known. Its ordinary string value is always the original Japanese
text, keeping existing validation, storage, logging and speech behaviour intact.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
import inspect
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent / "locales"
CATALOGS = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in _ROOT.glob("*.json")}
_context = ContextVar("yomiage_ui_audience", default=None)


def normalize_locale(locale):
    value = str(getattr(locale, "value", locale) or "").lower().replace("_", "-")
    language = value.split("-", 1)[0]
    return language if language in CATALOGS else "ja"


def translate(key, locale="ja", **values):
    language = normalize_locale(locale)
    template = CATALOGS.get(language, {}).get(key, CATALOGS.get("ja", {}).get(key, key))
    rendered = {name: render(value, language) for name, value in values.items()}
    try:
        return template.format_map(rendered) if values else template
    except (KeyError, ValueError, IndexError):
        fallback = CATALOGS.get("ja", {}).get(key, key)
        return fallback.format_map(rendered) if values else fallback


class UIString(str):
    def __new__(cls, value, renderer):
        instance = super().__new__(cls, value)
        instance.renderer = renderer
        return instance

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __str__(self):
        # Embed.add_field などの discord.py API は値を str() に通す。
        return self

    def __add__(self, other):
        if not isinstance(other, str):
            return NotImplemented
        return UIString(super().__add__(other), lambda locale: render(self, locale) + render(other, locale))

    def __radd__(self, other):
        if not isinstance(other, str):
            return NotImplemented
        return UIString(str.__add__(other, self), lambda locale: render(other, locale) + render(self, locale))


    def format(self, *args, **kwargs):
        original = str.format(self, *args, **kwargs)
        return UIString(original, lambda locale: render(self, locale).format(
            *(render(value, locale) for value in args),
            **{key: render(value, locale) for key, value in kwargs.items()}))

    def strip(self, chars=None):
        return UIString(str.strip(self, chars), lambda locale: render(self, locale).strip(chars))

    def replace(self, old, new, count=-1):
        return UIString(str.replace(self, old, new, count), lambda locale: render(self, locale).replace(old, new, count))

    def __getitem__(self, item):
        value = super().__getitem__(item)
        return UIString(value, lambda locale: render(self, locale)[item]) if isinstance(item, slice) else value


def ui(key, **values):
    return UIString(translate(key, "ja", **values), lambda locale: translate(key, locale, **values))


def ui_join(separator, values):
    values = list(values)
    original = separator.join(values)
    if not any(isinstance(value, UIString) for value in values):
        return original
    return UIString(original, lambda locale: separator.join(render(value, locale) for value in values))


def render(value, locale):
    return value.renderer(locale) if isinstance(value, UIString) else value


def resolve_locale(*, guild_id=None, user_id=None, discord_locale=None, personal=False):
    from src import user_data_db as database
    if personal and isinstance(user_id, int):
        language = database.get_user_language(user_id)
        if language != "default":
            return normalize_locale(language)
    if isinstance(guild_id, int):
        return normalize_locale(database.get_guild_language(guild_id))
    return "ja"


def interaction_locale(interaction, *, personal=True):
    return resolve_locale(
        guild_id=getattr(interaction, "guild_id", None) or getattr(getattr(interaction, "guild", None), "id", None),
        user_id=getattr(getattr(interaction, "user", None), "id", None),
        discord_locale=getattr(interaction, "locale", None), personal=personal,
    )


def locale_context(function):
    """Give each command/component coroutine its own audience, including errors."""
    signature = inspect.signature(function)
    @wraps(function)
    async def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        interaction = next((value for name, value in bound.arguments.items()
                            if name.endswith("interaction")), None)
        token = _context.set(interaction) if interaction is not None else None
        try:
            return await function(*args, **kwargs)
        finally:
            if token is not None:
                _context.reset(token)
    return wrapped


def localize_view(view, locale):
    import discord
    if view is None:
        return
    view._ui_locale = locale
    # 表示済みラベルとテンプレートを別々に保持する。
    # custom_id・選択値・初期値・入力値は変更しない。
    for item in [view, *list(getattr(view, "walk_children", lambda: getattr(view, "children", []))())]:
        sources = getattr(item, "_ui_sources", None)
        if sources is None:
            sources = {}
            item._ui_sources = sources
        for attr in ("label", "placeholder", "title"):
            value = getattr(item, attr, None)
            if isinstance(value, UIString):
                sources[attr] = value
            if attr in sources:
                rendered = render(sources[attr], locale)
                if attr == "label" and isinstance(item, discord.ui.TextInput):
                    rendered = rendered[:45]
                elif attr == "label" and isinstance(item, discord.ui.Button):
                    rendered = rendered[:80]
                elif attr == "placeholder" and isinstance(item, discord.ui.Select):
                    rendered = rendered[:150]
                elif attr == "title" and isinstance(item, discord.ui.Modal):
                    rendered = rendered[:45]
                setattr(item, attr, rendered)
        for option in getattr(item, "options", []):
            for attr in ("label", "description"):
                value = getattr(option, attr, None)
                # SelectOption は slots を使うため、元の値は親 View 側に保持する。
                key = (id(option), attr)
                if isinstance(value, UIString):
                    sources[key] = value
                if key in sources:
                    rendered = render(sources[key], locale)
                    setattr(option, attr, rendered[:100])


def localize_embed(embed, locale):
    import discord
    def convert(value):
        if isinstance(value, dict):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        return render(value, locale)
    return discord.Embed.from_dict(convert(embed.to_dict()))


async def ui_send(method, *args, **kwargs):
    """Render only tagged, bot-authored UI text at a Discord output boundary."""
    import discord
    interaction = _context.get()
    owner = getattr(method, "__self__", None)
    name = getattr(method, "__name__", "")
    if isinstance(owner, discord.InteractionResponse):
        interaction = owner._parent
    elif isinstance(owner, discord.Interaction):
        interaction = owner
    guild = getattr(owner, "guild", None)
    personal = bool(kwargs.get("ephemeral", False)) or name == "send_modal"
    if name in {"edit_message", "edit_original_response"}:
        message = getattr(interaction, "message", None)
        if name == "edit_original_response":
            message = getattr(interaction, "_original_response", None)
            response_type = getattr(getattr(interaction, "response", None), "type", None)
            personal = response_type == discord.InteractionResponseType.deferred_channel_message
            # defer(ephemeral=True) の指定は Discord の response オブジェクトに記録される。
            personal = getattr(getattr(interaction, "extras", {}), "get", lambda *_: personal)("ui_ephemeral", personal)
        else:
            personal = bool(getattr(getattr(message, "flags", None), "ephemeral", False))
    recipient_id = None
    recipient_locale = None
    if isinstance(owner, (discord.User, discord.Member)):
        recipient_id = owner.id
        recipient_locale = getattr(owner, "locale", None)
        personal = True
    elif isinstance(owner, discord.Message):
        personal = owner.flags.ephemeral
        if personal:
            locale = getattr(kwargs.get("view"), "_ui_locale", None)
        else:
            locale = None
        recipient = getattr(getattr(owner, "channel", None), "recipient", None)
        if recipient is not None:
            recipient_id = recipient.id
            recipient_locale = getattr(recipient, "locale", None)
            personal = True
    if interaction is not None:
        guild = guild or getattr(interaction, "guild", None)
    if isinstance(owner, discord.Message) and owner.flags.ephemeral and locale is not None:
        pass
    elif guild is not None:
        user_id = recipient_id or getattr(getattr(interaction, "user", None), "id", None)
        locale = resolve_locale(guild_id=guild.id, user_id=user_id, personal=personal)
    elif recipient_id is not None:
        locale = resolve_locale(user_id=recipient_id, discord_locale=recipient_locale, personal=True)
    elif interaction is not None:
        locale = interaction_locale(interaction)
    else:
        locale = resolve_locale(user_id=getattr(owner, "id", None),
                                discord_locale=getattr(owner, "locale", None), personal=True)
    if name == "defer":
        if interaction is not None:
            if not hasattr(interaction, "extras"):
                interaction.extras = {}
            interaction.extras["ui_ephemeral"] = personal
        return await method(*args, **kwargs)
    if args and name in {"send", "send_message", "reply", "edit", "edit_message", "edit_original_response"}:
        args = (render(args[0], locale), *args[1:])
    if "content" in kwargs:
        kwargs["content"] = render(kwargs["content"], locale)
    if kwargs.get("embed") is not None:
        kwargs["embed"] = localize_embed(kwargs["embed"], locale)
    if kwargs.get("embeds") is not None:
        kwargs["embeds"] = [localize_embed(embed, locale) for embed in kwargs["embeds"]]
    localize_view(kwargs.get("view"), locale)
    if name == "send_modal" and args:
        localize_view(args[0], locale)
    return await method(*args, **kwargs)


def ui_icon(key, japanese):
    """Translate bot-authored icon-bearing text, then resolve configured emoji."""
    def render_icon(locale):
        from src.custom_emojis import render as resolve_emoji
        return resolve_emoji(translate(key, locale))
    return UIString(str(japanese), render_icon)
