"""Central plan entitlement checks for bot features.

All plan-gated features must use these helpers. The configured bot administrator
is deliberately handled before subscription state so an expired or missing
Stripe record can never restrict that account.
"""
from src.i18n import ui

from collections.abc import Mapping


PLAN_LEVELS = {
    "free": 0,
    "light": 1,
    "premium": 2,
    "rich": 3,
}
READ_LENGTH_LIMITS = {
    "free": 80,
    "light": 120,
    "premium": 200,
    "rich": 400,
}
QUEUE_PRIORITIES = {
    "free": 0,
    "light": 1,
    "premium": 2,
    "rich": 3,
    "admin": 5,
}
CHIME_SCHEDULE_LIMITS = {
    "free": 3,
    "light": 6,
    "premium": 12,
    "rich": 24,
}
TRIGGER_LIMITS = {"free": 3, "light": 5, "premium": 20, "rich": 50}
PLAYLIST_RADIO_LIMITS = {"free": 1, "light": 2, "premium": 5, "rich": 10}
FEATURE_MINIMUM_PLANS = {
    "music_title_announce": "light",
    "join_sound": "premium",
    "system_messages": "premium",
    "bert_pronunciation": "premium",
}
ACTIVE_SUBSCRIPTION_STATUSES = frozenset({"active", "trialing"})
ADMIN_PLAN = "admin"


def is_bot_admin(user_id: int | str, admin_user_id: int | str) -> bool:
    """Return whether both values identify the configured bot administrator."""
    normalized_user_id = str(user_id).strip()
    normalized_admin_id = str(admin_user_id).strip()
    return bool(normalized_user_id) and normalized_user_id == normalized_admin_id


def effective_plan(
    user_id: int | str,
    *,
    admin_user_id: int | str,
    plan: str | None = None,
    subscription_status: str | None = None,
) -> str:
    """Resolve an account to ``admin``, an active paid plan, or ``free``."""
    if is_bot_admin(user_id, admin_user_id):
        return ADMIN_PLAN

    normalized_plan = (plan or "").strip().lower()
    normalized_status = (subscription_status or "").strip().lower()
    if (
        normalized_status in ACTIVE_SUBSCRIPTION_STATUSES
        and normalized_plan in PLAN_LEVELS
    ):
        return normalized_plan
    return "free"


def has_plan_access(
    user_id: int | str,
    required_plan: str,
    *,
    admin_user_id: int | str,
    plan: str | None = None,
    subscription_status: str | None = None,
) -> bool:
    """Check a minimum plan requirement, always allowing the bot administrator."""
    normalized_required = required_plan.strip().lower()
    if normalized_required not in PLAN_LEVELS:
        raise ValueError(ui('ui.91476acbbb35', v0=required_plan))

    current = effective_plan(
        user_id,
        admin_user_id=admin_user_id,
        plan=plan,
        subscription_status=subscription_status,
    )
    return current == ADMIN_PLAN or PLAN_LEVELS[current] >= PLAN_LEVELS[normalized_required]


def plan_limit(
    user_id: int | str,
    limits: Mapping[str, int | None],
    *,
    admin_user_id: int | str,
    plan: str | None = None,
    subscription_status: str | None = None,
) -> int | None:
    """Return a plan limit; ``None`` means unlimited for the bot administrator."""
    current = effective_plan(
        user_id,
        admin_user_id=admin_user_id,
        plan=plan,
        subscription_status=subscription_status,
    )
    if current == ADMIN_PLAN:
        return None
    if current not in limits:
        raise ValueError(ui('ui.3b2ad5614414', v0=current))
    return limits[current]


class PlanAccessStore:
    """In-memory snapshot of active plans received from the signed web API."""

    def __init__(self, admin_user_id: int | str, free_grants=None):
        self.admin_user_id = admin_user_id
        self.free_grants = free_grants
        self._plans: dict[str, str] = {}
        self._server_boosts: dict[str, int] = {}
        self._voter_priorities: dict[str, int] = {}

    def replace(
        self,
        entitlements: Mapping[object, object] | None,
        server_boosts: Mapping[object, object] | None = None,
        voter_priorities: Mapping[object, object] | None = None,
    ) -> None:
        """Atomically replace active user plans and server-priority slots."""
        validated: dict[str, str] = {}
        if isinstance(entitlements, Mapping):
            for raw_user_id, raw_plan in entitlements.items():
                user_id = str(raw_user_id).strip()
                plan = str(raw_plan).strip().lower()
                if user_id.isdigit() and plan in PLAN_LEVELS and plan != "free":
                    validated[user_id] = plan
        validated_boosts: dict[str, int] = {}
        if isinstance(server_boosts, Mapping):
            for raw_guild_id, raw_priority in server_boosts.items():
                guild_id = str(raw_guild_id).strip()
                try:
                    priority = int(raw_priority)
                except (TypeError, ValueError):
                    continue
                if guild_id.isdigit() and priority in {1, 2, 3, 4, 5}:
                    validated_boosts[guild_id] = priority
        self._plans = validated
        self._server_boosts = validated_boosts
        validated_voters: dict[str, int] = {}
        if isinstance(voter_priorities, Mapping):
            for raw_user_id, raw_priority in voter_priorities.items():
                user_id = str(raw_user_id).strip()
                try:
                    priority = int(raw_priority)
                except (TypeError, ValueError):
                    continue
                if user_id.isdigit() and priority == 1:
                    validated_voters[user_id] = priority
        self._voter_priorities = validated_voters

    def plan_for(self, user_id: int | str | None) -> str:
        if user_id is not None and is_bot_admin(user_id, self.admin_user_id):
            return ADMIN_PLAN
        paid = self._plans.get(str(user_id).strip(), "free")
        granted = self.free_grants.active_plan(user_id) if self.free_grants is not None else None
        return granted if granted and PLAN_LEVELS[granted] > PLAN_LEVELS[paid] else paid

    def has_access(self, user_id: int | str | None, required_plan: str) -> bool:
        required = required_plan.strip().lower()
        if required not in PLAN_LEVELS:
            raise ValueError(ui('ui.91476acbbb35', v0=required_plan))
        current = self.plan_for(user_id)
        return current == ADMIN_PLAN or PLAN_LEVELS[current] >= PLAN_LEVELS[required]

    def shared_premium_in_voice(self, guild, user_id: int | str | None) -> bool:
        """Share voice-only benefits while both users are in the bot's VC."""
        if guild is None or user_id is None:
            return False
        voice_client = getattr(guild, "voice_client", None)
        if voice_client is None or not voice_client.is_connected():
            return False
        channel = getattr(voice_client, "channel", None)
        members = getattr(channel, "members", ()) if channel is not None else ()
        if not any(str(getattr(member, "id", "")) == str(user_id) for member in members):
            return False
        for member in members:
            if getattr(member, "bot", False):
                continue
            plan = self.plan_for(member.id)
            if plan == ADMIN_PLAN or PLAN_LEVELS.get(plan, 0) >= PLAN_LEVELS["premium"]:
                return True
        return False

    def read_length_limit(self, user_id: int | str | None, *, guild=None) -> int | None:
        current = self.plan_for(user_id)
        if current == ADMIN_PLAN:
            return None
        limit = READ_LENGTH_LIMITS[current]
        return max(limit, READ_LENGTH_LIMITS["premium"]) if self.shared_premium_in_voice(guild, user_id) else limit

    def server_priority(self, guild_id: int | str | None) -> int:
        return self._server_boosts.get(str(guild_id).strip(), 0)

    def has_vote_priority(self, user_id: int | str | None) -> bool:
        """Return whether a current Top.gg vote grants queue priority."""
        return self._voter_priorities.get(str(user_id).strip(), 0) == 1

    def queue_priority(
        self,
        user_id: int | str | None,
        guild_id: int | str | None = None,
        *, guild=None,
    ) -> int:
        return max(
            QUEUE_PRIORITIES[self.plan_for(user_id)],
            self.server_priority(guild_id),
            self._voter_priorities.get(str(user_id).strip(), 0),
            QUEUE_PRIORITIES["premium"] if self.shared_premium_in_voice(guild, user_id) else 0,
        )

    def chime_schedule_limit(self, user_id: int | str | None) -> int | None:
        current = self.plan_for(user_id)
        return None if current == ADMIN_PLAN else CHIME_SCHEDULE_LIMITS[current]

    def trigger_limit(self, user_id: int | str | None) -> int | None:
        current = self.plan_for(user_id)
        return None if current == ADMIN_PLAN else TRIGGER_LIMITS[current]

    def playlist_radio_limit(self, user_id: int | str | None) -> int | None:
        current = self.plan_for(user_id)
        return None if current == ADMIN_PLAN else PLAYLIST_RADIO_LIMITS[current]

    def has_feature(self, user_id: int | str | None, feature: str) -> bool:
        required = FEATURE_MINIMUM_PLANS.get(feature)
        if required is None:
            raise ValueError(ui('ui.98c70c14642f', v0=feature))
        return self.has_access(user_id, required)
