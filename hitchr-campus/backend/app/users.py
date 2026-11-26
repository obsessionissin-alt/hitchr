"""User shaping helpers shared by v1 endpoints."""
from typing import Any, Dict

# Fields a user may see about themselves. Never include tokens or internal flags.
_SELF_FIELDS = (
    "id",
    "phone",
    "phone_verified",
    "name",
    "college",
    "workplace",
    "email",
    "avatar",
    "role",
    "campus_verified",
    "badges",
    "trust_score",
    "created_at",
)


def public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: user.get(k) for k in _SELF_FIELDS}
    out["profile_complete"] = bool((user.get("name") or "").strip()) and bool(
        (user.get("college") or user.get("workplace") or "").strip()
    )
    return out
