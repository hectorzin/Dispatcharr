"""Defaults and validation for the EPG matcher profiles stored in CoreSettings."""

PROFILE_DEFAULTS = {
    "manual_bulk": {
        "fuzzy_high_confidence": 90, "fuzzy_skip_ml": 80,
        "fuzzy_medium_confidence": 70, "ml_high_confidence": 0.75,
        "ml_last_resort": 0.65, "fuzzy_last_resort_min": 50,
        "fuzzy_enabled": True, "ml_enabled": True,
    },
    "manual_individual": {
        "fuzzy_high_confidence": 85, "fuzzy_skip_ml": 75,
        "fuzzy_medium_confidence": 40, "ml_high_confidence": 0.65,
        "ml_last_resort": 0.50, "fuzzy_last_resort_min": 20,
        "fuzzy_enabled": True, "ml_enabled": True,
    },
    "automatic": {
        "fuzzy_high_confidence": 98, "fuzzy_skip_ml": 98,
        "fuzzy_medium_confidence": 95, "ml_high_confidence": 0.95,
        "ml_last_resort": 0.95, "fuzzy_last_resort_min": 95,
        "fuzzy_enabled": True, "ml_enabled": False,
    },
}


def profile_setting_key(profile, setting):
    return f"epg_match_{profile}_{setting}"


def profile_values(settings, profile):
    """Merge stored values with defaults (also supports settings written pre-feature)."""
    defaults = PROFILE_DEFAULTS[profile]
    return {
        key: settings.get(profile_setting_key(profile, key), default)
        for key, default in defaults.items()
    }


def validate_profile_settings(value):
    """Raise ValueError for invalid configured thresholds or threshold ordering."""
    if not isinstance(value, dict):
        return
    for profile, defaults in PROFILE_DEFAULTS.items():
        values = profile_values(value, profile)
        for key, default in defaults.items():
            setting_key = profile_setting_key(profile, key)
            if setting_key not in value:
                continue
            current = values[key]
            if key.endswith("_enabled"):
                if not isinstance(current, bool):
                    raise ValueError(f"{setting_key} must be a boolean")
                continue
            try:
                number = float(current)
            except (TypeError, ValueError):
                raise ValueError(f"{setting_key} must be numeric")
            maximum = 1 if key.startswith("ml_") else 100
            if isinstance(current, bool) or not 0 <= number <= maximum:
                raise ValueError(f"{setting_key} must be between 0 and {maximum}")
            values[key] = number
            value[setting_key] = int(number) if key.startswith("fuzzy_") and number.is_integer() else number
        if values["fuzzy_high_confidence"] < values["fuzzy_skip_ml"]:
            raise ValueError(f"{profile}: fuzzy high confidence must be >= fuzzy skip ML")
        if values["fuzzy_skip_ml"] < values["fuzzy_medium_confidence"]:
            raise ValueError(f"{profile}: fuzzy skip ML must be >= fuzzy medium confidence")
        if values["fuzzy_last_resort_min"] > values["fuzzy_medium_confidence"]:
            raise ValueError(f"{profile}: fuzzy last resort minimum must be <= fuzzy medium confidence")
        if values["ml_high_confidence"] < values["ml_last_resort"]:
            raise ValueError(f"{profile}: ML high confidence must be >= ML last resort")
