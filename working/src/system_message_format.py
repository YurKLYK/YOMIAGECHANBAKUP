"""Safe formatting for administrator-customizable speech messages."""

from string import Formatter


def is_valid_system_message_template(template, required_placeholder: str) -> bool:
    """Allow only the placeholder that belongs to one system-message type."""
    required_name = required_placeholder.strip("{}")
    try:
        fields = []
        for _literal, field_name, format_spec, conversion in Formatter().parse(
            str(template or "")
        ):
            if field_name is None:
                continue
            if format_spec or conversion is not None:
                return False
            fields.append(field_name)
    except ValueError:
        return False
    return required_name in fields and all(field == required_name for field in fields)


def format_system_message(template, default, **values) -> str:
    """Format a saved template, falling back when legacy data is malformed."""

    try:
        return str(template).format(**values)
    except (KeyError, ValueError, IndexError, AttributeError):
        return str(default).format(**values)


def legacy_member_notice_template(template, *, joined: bool) -> str | None:
    """Turn a saved pre-system-message template into one event's editable text."""
    value = str(template or "")
    if not value or value == "{name}さんが{action}しました":
        return None
    try:
        fields = []
        for _literal, field, spec, conversion in Formatter().parse(value):
            if field is not None:
                if spec or conversion is not None:
                    return None
                fields.append(field)
        if "name" not in fields or any(field not in {"name", "action"} for field in fields):
            return None
        converted = value.format(name="{name}", action="入室" if joined else "退出")
    except (KeyError, ValueError, IndexError):
        return None
    return converted if is_valid_system_message_template(converted, "{name}") else None
