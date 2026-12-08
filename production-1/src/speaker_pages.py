"""Discord's 25-option speaker selector, paged without changing stored IDs."""

import discord

from src.i18n import ui


PAGE_SIZE = 25


def page_count(choices, *, include_default=False):
    size = PAGE_SIZE - int(include_default)
    return max(1, (len(choices) + size - 1) // size)


def page_for(choices, speaker_id, *, include_default=False):
    size = PAGE_SIZE - int(include_default)
    for index, choice in enumerate(choices):
        if str(choice.value) == str(speaker_id):
            return index // size
    return 0


def options(choices, page, current=None, *, include_default=False):
    # A character override needs one slot for the server default option.
    size = PAGE_SIZE - int(include_default)
    result = []
    if include_default:
        result.append(discord.SelectOption(
            label=ui('ui.8a4d2e6b2651'), value="default", default=current is None,
        ))
    for choice in list(choices)[page * size:(page + 1) * size]:
        result.append(discord.SelectOption(
            label=str(choice.name)[:100], value=str(choice.value),
            default=current is not None and str(choice.value) == str(current),
        ))
    return result
