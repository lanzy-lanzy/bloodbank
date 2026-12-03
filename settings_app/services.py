"""Accessors for SystemSetting with safe fallbacks."""
from settings_app.models import SystemSetting

STORAGE_POSITIONS_KEY = "storage_positions"
DEFAULT_STORAGE_POSITIONS = [
    "Shelf 1",
    "Shelf 2",
    "Shelf 3",
    "Shelf 4",
    "Shelf 5",
    "Rack A",
    "Rack B",
    "Rack C",
    "Quarantine Tray 1",
    "Quarantine Tray 2",
    "Freezer Shelf 1",
    "Freezer Shelf 2",
]


def get_setting(key: str, default=None):
    setting = SystemSetting.objects.filter(key=key).first()
    if setting is None or setting.value in ("", None):
        return default
    value = setting.typed_value()
    return default if value is None else value


def get_int_setting(key: str, default: int | None = None) -> int | None:
    value = get_setting(key, None)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_bool_setting(key: str, default: bool = False) -> bool:
    value = get_setting(key, None)
    if value is None:
        return default
    return str(value).lower() in ("1", "true", "yes", "on")


def set_setting(key: str, value, *, user=None, category="general", value_type="str",
                description="", audit_request=None):
    """Create-or-update a setting; audited when a request/actor is supplied."""
    setting, created = SystemSetting.objects.get_or_create(
        key=key, defaults={"category": category, "value_type": value_type, "description": description}
    )
    before = None if created else setting.value
    setting.value = str(value)
    setting.updated_by = user
    setting.save()
    if user is not None:
        from audit import services as audit
        audit.log(audit_request, user=user, action="SYSTEM_SETTING_CHANGED", module="settings",
                  obj=setting, before={"value": before}, after={"value": setting.value},
                  description=f"Setting '{key}' changed from {before!r} to {setting.value!r}")
    return setting


def get_storage_positions() -> list[str]:
    """Return configured storage positions (one per line in SystemSetting)."""
    setting = SystemSetting.objects.filter(key=STORAGE_POSITIONS_KEY).first()
    if setting is None:
        return list(DEFAULT_STORAGE_POSITIONS)
    return [line.strip() for line in setting.value.splitlines() if line.strip()]


def save_storage_positions(positions: list[str], *, user=None, audit_request=None) -> list[str]:
    """Persist deduplicated storage position options in SystemSetting (audited)."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in positions:
        val = item.strip()[:60]
        if val and val.lower() not in seen:
            seen.add(val.lower())
            cleaned.append(val)
    set_setting(
        STORAGE_POSITIONS_KEY,
        "\n".join(cleaned),
        user=user,
        category="inventory",
        value_type="str",
        description="Storage position dropdown options for blood bags.",
        audit_request=audit_request,
    )
    return cleaned
