import re


URL_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def is_url(text):
    return bool(URL_PATTERN.fullmatch(text.strip()))


def replace_urls(text, replacement="URL"):
    return URL_PATTERN.sub(replacement, text)


def is_bot_command(text):
    bot_commands = ("m!", "M!", ";;")
    return text.lstrip().startswith(bot_commands)


def ignore_check(text):
    return not text.strip() or is_bot_command(text)
