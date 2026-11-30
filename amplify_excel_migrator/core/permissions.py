"""Cognito group names of the team-based permission model.

A team and a role share one group name (`<SLUG>_USER` / `<SLUG>_ADMIN`) because
"admin" only means anything relative to a team; `SUPER_ADMINS` spans all teams.
"""

import base64
import json
import re
from typing import Any, List, Optional, Set

SUPER_ADMINS = "SUPER_ADMINS"
_TEAM_GROUP_RE = re.compile(r"^(.+)_(?:USER|ADMIN)$")


def token_groups(id_token: Any) -> Optional[List[str]]:
    """The `cognito:groups` claim, or None if the token can't be read. Not a signature check."""
    if not isinstance(id_token, str):
        return None
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return list(claims.get("cognito:groups", []))
    except (IndexError, ValueError, AttributeError, TypeError):
        return None


def team_slugs(groups: List[str]) -> Set[str]:
    return {match.group(1) for group in groups if (match := _TEAM_GROUP_RE.match(group))}


def user_group(team_slug: str) -> str:
    return f"{team_slug}_USER"


def admin_group(team_slug: str) -> str:
    return f"{team_slug}_ADMIN"


def editor_groups_for(team_slug: str) -> List[str]:
    return [user_group(team_slug), admin_group(team_slug)]
