from __future__ import annotations

from typing import Any

# 这些字段名或内容绝不能进入 API 响应、run result、run events、audit logs 或协作日志。
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "vendor_secret",
        "unit_cost_usd",
        "rebate",
        "contract_secret",
        "credential",
        "credentials",
        "token",
        "access_token",
        "api_key",
        "apikey",
        "password",
        "secret",
        # 内部调试字段
        "debug",
        "candidate_note",
        "traceback",
        "stacktrace",
        "stack_trace",
    }
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in SENSITIVE_KEYS:
        return True
    # 兜底子串：避免误伤 token_cost 等合法字段，不使用裸 "token"。
    return any(marker in lowered for marker in ("secret", "credential", "password"))


def redact(value: Any) -> Any:
    """递归剥离敏感字段，返回脱敏后的副本。

    不修改入参对象；用于所有写入 result / events / audit 的数据。
    """
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items() if not _is_sensitive_key(str(k))}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value
