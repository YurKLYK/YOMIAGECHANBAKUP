"""Text normalization shared by speech synthesis backends."""

import re
import unicodedata
from html import unescape


_SPACES = re.compile(r"\s+")
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_CUSTOM_EMOJI = re.compile(
    r"<\s*a?\s*:\s*(?P<name>[^:<>\r\n]{1,64})\s*:\s*[0-9]{5,25}\s*>",
    re.IGNORECASE,
)
# discord.py の変換経路によっては、絵文字記法から山括弧が欠けることがある。
# Snowflake ID の桁数を条件にし、"時刻:123" のような通常文と区別する。
_BARE_CUSTOM_EMOJI = re.compile(
    r"(?<![\w:])a?\s*:\s*(?P<name>[A-Za-z0-9_]{1,64})\s*:\s*[0-9]{15,22}(?![0-9])",
    re.IGNORECASE,
)
_KEYCAP_EMOJI = re.compile(r"[#*0-9]\ufe0f?\u20e3")
_DISCORD_MENTION = re.compile(r"<(@[!&]?|#)[0-9]+>")
_MARKDOWN_MARKS = re.compile(r"[`*_~|]+")
_SYMBOL_WORDS = str.maketrans(
    {
        "%": " パーセント ",
        "+": " プラス ",
        "&": " アンド ",
        "=": " イコール ",
        "@": " アット ",
        "#": " シャープ ",
        "$": " ドル ",
        "¥": " 円 ",
        "￥": " 円 ",
        "€": " ユーロ ",
        "£": " ポンド ",
        "×": " かける ",
        "÷": " わる ",
        "°": " 度 ",
        "℃": " 度 ",
    }
)


def _strip_discord_markdown(text: str, read_custom_emoji_names: bool = False) -> str:
    # カスタム絵文字名は本文ではなくラベルとして扱う。
    # 読み上げると <:party_time:...> のような装飾絵文字まで音声化される。
    text = render_custom_emojis(text, read_custom_emoji_names=read_custom_emoji_names)
    text = _DISCORD_MENTION.sub(" ユーザー ", text)
    text = _MARKDOWN_LINK.sub(r"\1", text)
    return _MARKDOWN_MARKS.sub("", text)


def strip_custom_emojis(value) -> str:
    """Remove Discord custom emoji markup before other text conversions."""
    text = unescape(str(value or ""))
    return _BARE_CUSTOM_EMOJI.sub(" ", _CUSTOM_EMOJI.sub(" ", text))


def render_custom_emojis(value, *, read_custom_emoji_names: bool = False) -> str:
    """Keep only custom emoji names when enabled; never keep their IDs."""
    text = unescape(str(value or ""))
    def replace(match):
        return f" {match.group('name').strip().replace('_', ' ')} " if read_custom_emoji_names else " "
    return _BARE_CUSTOM_EMOJI.sub(replace, _CUSTOM_EMOJI.sub(replace, text))


def normalize_tts_text(value, *, read_custom_emoji_names: bool = False) -> str:
    """Return text Open JTalk can parse without logging the original message.

    Discord messages may contain emoji joiners, variation selectors and other
    control/symbol code points that make JPCommon label generation fail. Keep
    pronounceable letters, numbers, marks and punctuation, replacing symbol
    runs with spaces. Symbol-only messages return an empty string so callers
    can silently skip them.
    """

    # Webhook や interaction では ``&lt;:name:id&gt;`` のように
    # エスケープされた記法が届くため、絵文字の判定前に復元する。
    source = _strip_discord_markdown(unescape(str(value or "")), read_custom_emoji_names)
    # キーキャップ絵文字は数字・#・*と結合文字で構成される。
    # 記号の除去前に全体を取り除き、数字だけが残るのを防ぐ。
    source = _KEYCAP_EMOJI.sub(" ", source)
    # "%" や "+" だけの投稿は読み上げない。
    # 記号の読みは、文字や数字を含む本文に付随するときだけ有効にする。
    if not any(unicodedata.category(character)[0] in {"L", "N"} for character in source):
        return ""
    source = source.translate(_SYMBOL_WORDS)
    normalized = unicodedata.normalize("NFKC", source)
    characters = []
    has_word = False
    for character in normalized:
        category = unicodedata.category(character)
        family = category[0]
        if family in {"L", "N", "M"}:
            characters.append(character)
            has_word = has_word or family in {"L", "N"}
        elif family in {"P", "Z"} or character in {"\n", "\r", "\t"}:
            characters.append(character if family == "P" else " ")
        else:
            characters.append(" ")
    result = _SPACES.sub(" ", "".join(characters)).strip()
    return result if result and has_word else ""
