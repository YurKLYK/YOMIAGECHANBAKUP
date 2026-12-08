"""discord.py 2.7.1 の Python 3.13 向け Markdown エスケープ互換処理。"""

import re

import discord


def escape_markdown(text: str) -> str:
    """上流と同じ文字列を返し、2.7.1 の re.sub 警告を避ける。"""
    if discord.__version__ != "2.7.1":
        return discord.utils.escape_markdown(text)

    # 2.7.1 は count/flags を位置引数で渡す。正規表現と置換規則は同版と
    # 揃え、上流の修正版を含むバージョンへ更新したら通常の呼び出しに戻す。
    regex = f"(?:{discord.utils._URL_REGEX}|{discord.utils._MARKDOWN_STOCK_REGEX})"

    def replacement(match: re.Match[str]) -> str:
        groups = match.groupdict()
        return groups["url"] if groups.get("url") else "\\" + groups["markdown"]

    return re.sub(regex, replacement, text, count=0, flags=re.MULTILINE)
