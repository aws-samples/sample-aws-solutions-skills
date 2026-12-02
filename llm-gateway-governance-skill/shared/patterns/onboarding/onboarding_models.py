"""Shared by the generated scripts/gateway_auth.py setup and gen-onboarding.py."""

CLAUDE_ROLES = ("opus", "sonnet", "haiku", "fable")


def selected_aliases(raw):
    """Validate the operator's tested, team-allowed selection. There is no catalog fallback."""
    roles = (*CLAUDE_ROLES, "gpt")
    if not isinstance(raw, dict) or not raw or raw.keys() - set(roles):
        raise ValueError("modelAliases must map at least one of opus, sonnet, haiku, fable, gpt to a tested gateway alias")
    for role, alias in raw.items():
        if not isinstance(alias, str) or not alias or alias != alias.strip() or not alias.isprintable():
            raise ValueError(f"modelAliases.{role} must be a non-empty alias without surrounding whitespace or control characters")
    return {role: raw[role] for role in roles if role in raw}


def audience_sso_role(config, flat):
    """The team's permission set may differ from the stack's initial/default role."""
    sso = config.get("sso") or {}
    if "roleName" not in sso:
        return flat.get("SsoRoleName", "")
    role = sso["roleName"]
    if not isinstance(role, str) or not role or role != role.strip() or not role.isprintable():
        raise ValueError("sso.roleName must be the target team's permission-set name")
    return role


def claude_model_fields(aliases):
    """Only advertise selected roles; pin the initial model even for a single-tier deployment."""
    selected = {role: aliases[role] for role in CLAUDE_ROLES if role in aliases}
    if not selected:
        return {}
    first = next(selected[r] for r in ("sonnet", "opus", "haiku", "fable") if r in selected)
    return {
        "env": {"ANTHROPIC_MODEL": first,
                **{f"ANTHROPIC_DEFAULT_{role.upper()}_MODEL": alias for role, alias in selected.items()}},
        "availableModels": list(dict.fromkeys(selected.values())),
    }
