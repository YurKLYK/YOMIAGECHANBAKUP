"""Additional trigger-editing restriction; administrator remains mandatory."""


def can_manage_triggers(guild, member, database):
    permissions = getattr(member, "guild_permissions", None)
    if not permissions or not permissions.administrator:
        return False
    role_id = database.get_guild_trigger_role(guild.id)
    if role_id is None or member.id == guild.owner_id:
        return True
    return any(role.id == role_id for role in getattr(member, "roles", ()))
