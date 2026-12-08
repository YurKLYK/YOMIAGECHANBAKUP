"""Validated, revisioned congestion policy stored by the control API."""

from __future__ import annotations

import json

from src.plan_access import PLAN_LEVELS


MODES = frozenset({"OFF", "MONITOR", "DRY_RUN", "ACTIVE"})
THRESHOLDS = (
    "clear_connections", "busy_connections", "queue_connections",
    "operational_limit", "safety_limit",
)
DEFAULT_POLICY = {
    "mode": "OFF",
    "emergency_stop": False,
    "global": {key: None for key in THRESHOLDS},
    "instances": {},
    "plans": {
        plan: {"priority": level, "session_minutes": None}
        for plan, level in PLAN_LEVELS.items()
    },
    "queue_enabled": False,
    "time_limits_enabled": False,
    "load_control_enabled": False,
    "busy_seconds": 60,
    "clear_seconds": 120,
    "cooldown_seconds": 120,
    "notification_minutes": [10, 5, 1],
}


def validate_policy(value: dict) -> dict:
    """Reject incomplete or contradictory policies instead of silently fixing them."""
    if not isinstance(value, dict) or set(value) != set(DEFAULT_POLICY):
        raise ValueError("混雑設定の項目が不足または不正です。")
    policy = json.loads(json.dumps(value))
    if policy["mode"] not in MODES or type(policy["emergency_stop"]) is not bool:
        raise ValueError("運用モードまたは緊急停止状態が不正です。")
    if policy["emergency_stop"] and policy["mode"] == "ACTIVE":
        raise ValueError("緊急停止中はACTIVEにできません。")
    for key in ("queue_enabled", "time_limits_enabled", "load_control_enabled"):
        if type(policy[key]) is not bool:
            raise ValueError(f"{key} は真偽値で指定してください。")
    for key in ("busy_seconds", "clear_seconds", "cooldown_seconds"):
        if type(policy[key]) is not int or not 0 <= policy[key] <= 3600:
            raise ValueError(f"{key} は0～3600秒で指定してください。")
    minutes = policy["notification_minutes"]
    if (not isinstance(minutes, list) or not minutes or len(minutes) > 5
            or any(type(n) is not int or not 1 <= n <= 1440 for n in minutes)
            or minutes != sorted(set(minutes), reverse=True)):
        raise ValueError("通知時刻は重複のない1～1440分の降順で指定してください。")

    def validate_thresholds(thresholds, label):
        if not isinstance(thresholds, dict) or set(thresholds) != set(THRESHOLDS):
            raise ValueError(f"{label}の閾値項目が不正です。")
        for key, count in thresholds.items():
            if count is not None and (type(count) is not int or not 1 <= count <= 10000):
                raise ValueError(f"{label}の{key}は1～10000接続で指定してください。")
        values = [thresholds[key] for key in THRESHOLDS]
        if any(value is not None for value in values) and not all(value is not None for value in values):
            raise ValueError(f"{label}の閾値は5項目すべて指定してください。")
        if all(value is not None for value in values) and values != sorted(values):
            raise ValueError(f"{label}の閾値は解除≤混雑≤待機≤運用≤安全の順にしてください。")

    validate_thresholds(policy["global"], "全体")
    if not isinstance(policy["instances"], dict):
        raise ValueError("号機別設定が不正です。")
    for instance, thresholds in policy["instances"].items():
        if not isinstance(instance, str) or not instance or len(instance) > 100:
            raise ValueError("号機IDが不正です。")
        validate_thresholds(thresholds, instance)
    if not isinstance(policy["plans"], dict) or set(policy["plans"]) != set(PLAN_LEVELS):
        raise ValueError("プラン別設定が不正です。")
    previous_priority = -1
    previous_minutes = -1
    for plan in PLAN_LEVELS:
        entry = policy["plans"][plan]
        if not isinstance(entry, dict) or set(entry) != {"priority", "session_minutes"}:
            raise ValueError(f"{plan}の設定が不正です。")
        priority, session_minutes = entry["priority"], entry["session_minutes"]
        if type(priority) is not int or not 0 <= priority <= 100 or priority < previous_priority:
            raise ValueError("上位プランの接続優先度を下位より低くできません。")
        if session_minutes is not None and (type(session_minutes) is not int or not 1 <= session_minutes <= 10080):
            raise ValueError(f"{plan}の利用時間は1～10080分または無制限で指定してください。")
        if previous_minutes == -2 and session_minutes is not None:
            raise ValueError("上位プランの利用時間を下位より短くできません。")
        if session_minutes is not None and previous_minutes >= 0 and session_minutes < previous_minutes:
            raise ValueError("上位プランの利用時間を下位より短くできません。")
        previous_priority = priority
        previous_minutes = -2 if session_minutes is None else session_minutes
    if policy["mode"] == "ACTIVE":
        if policy["global"]["safety_limit"] is None:
            raise ValueError("ACTIVEには実測に基づく接続閾値が必要です。")
        if policy["time_limits_enabled"] and policy["plans"]["free"]["session_minutes"] is None:
            raise ValueError("時間制限を有効にするには無料プランの利用時間が必要です。")
    return policy
