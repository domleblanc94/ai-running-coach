"""Optional typed athlete facts and explicit legacy reconciliation, no inference."""
from copy import deepcopy
from datetime import datetime, date, time
import hashlib
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .domain import DomainError, SPORTS, day, fields, number, require, text

FACT_FIELDS = {"age", "weight", "resting_hr", "max_hr", "lactate_threshold", "sporting_background", "history_12_months", "history_previous", "coach_name", "athlete_name", "coaching_style"}
PROFILE_FIELDS = {"schema_version", "timezone", "mode", "sport_zones", "training_mode", "review_detail", "sport_settings", "athlete_facts", "active_injuries", "safety_constraints", "preferences", "communication_preferences", "provenance", "reconciliation", "baseline_learning"}
AVAILABILITY_FIELDS = {"schema_version", "timezone", "weekly_minutes", "exceptions", "sport_weekly_minutes", "sport_exceptions", "windows", "sport_windows", "preferred_long_days", "provenance"}
REPORT_FIELDS = {"date", "rpe", "comment", "session_id", "activity_id", "supersedes_id", "topic", "status", "felt_effort", "limiting_factor", "recovery", "fuel", "fluid", "gi_symptoms", "provenance"}


def provenance(value):
    fields(value, {"source", "recorded_at", "effective_at", "source_hash"}, {"source"})
    text(value["source"], "fact source", 128)
    for name in ("recorded_at", "effective_at", "source_hash"):
        if value.get(name) is not None:
            text(value[name], name, 128)
    return deepcopy(value)


def fact(value, name="fact"):
    fields(value, {"status", "value", "unit", "basis", "provenance"}, {"status", "value", "provenance"})
    require(value["status"] in {"known", "unknown", "none"}, "Invalid fact status")
    if value["status"] != "known":
        require(value["value"] is None, "Unknown/none facts cannot assert a value")
    else:
        require(type(value["value"]) in (str, int, float, bool), "Invalid fact value")
        if isinstance(value["value"], str):
            text(value["value"], name, 4000)
        elif type(value["value"]) in (int, float):
            number(value["value"], name)
    if "basis" in value:
        require(value["basis"] in {"total", "per_hour", "unknown"}, "Invalid observation basis")
    if value.get("unit") is not None:
        text(value["unit"], "fact unit", 64)
    provenance(value["provenance"])
    units = {"age": "years", "weight": "kg", "resting_hr": "bpm", "max_hr": "bpm", "ftp_watts": "watts", "css_seconds_per_100m": "seconds_per_100m", "pool_length_m": "metres"}
    if name in units and value["status"] == "known":
        require(type(value["value"]) in (int, float) and value.get("unit") == units[name], "Physiological quantities require explicit numeric units")
    return deepcopy(value)


def _zone(value):
    fields(value, {"unit", "bounds", "source", "method"}, {"unit", "bounds", "source"})
    require(value["unit"] in {"bpm", "watts", "seconds_per_km", "seconds_per_100m"}, "Invalid zone unit")
    text(value["source"], "zone source", 128)
    require(isinstance(value["bounds"], list) and 1 <= len(value["bounds"]) <= 20, "Invalid zone bounds")
    for bound in value["bounds"]:
        number(bound, "zone bound")
    require(value["bounds"] == sorted(set(value["bounds"])), "Zone bounds must ascend")
    if "method" in value:
        text(value["method"], "zone method", 256)


def _minutes(value):
    require(isinstance(value, dict) and not set(value) - {str(index) for index in range(7)}, "Invalid weekday minutes")
    for minutes in value.values():
        if minutes is not None:
            number(minutes, "available minutes")
            require(minutes <= 1440, "Available minutes exceed day")


def _exceptions(value):
    require(isinstance(value, dict) and len(value) <= 366, "Invalid dated exceptions")
    for when, minutes in value.items():
        day(when)
        if minutes is not None:
            number(minutes, "exception minutes")
            require(minutes <= 1440, "Exception minutes exceed day")


def _windows(value):
    require(isinstance(value, list) and len(value) <= 100, "Invalid availability windows")
    intervals = {}
    for item in value:
        fields(item, {"weekday", "start", "end"}, {"weekday", "start", "end"})
        require(type(item["weekday"]) is int and 0 <= item["weekday"] <= 6, "Invalid weekday")
        try:
            start, end = time.fromisoformat(item["start"]), time.fromisoformat(item["end"])
            require(start.tzinfo is None and end.tzinfo is None and start < end, "Availability windows must be ascending local times")
            intervals.setdefault(item["weekday"], []).append((start, end))
        except (TypeError, ValueError):
            raise DomainError("invalid_input", "Invalid availability time") from None
    for entries in intervals.values():
        ordered = sorted(entries)
        require(all(ordered[index - 1][1] <= ordered[index][0] for index in range(1, len(ordered))), "Availability windows must not overlap")


def validate_profile(data):
    fields(data, PROFILE_FIELDS, {"timezone"})
    try:
        ZoneInfo(data["timezone"])
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise DomainError("invalid_input", "Invalid timezone") from None
    result = deepcopy(data)
    result.setdefault("mode", "advanced")
    require(result["mode"] in {"advanced", "low_token"} or result["mode"] is None and data.get("reconciliation", {}).get("status") == "blocked", "Invalid mode")
    if "schema_version" in data:
        require(type(data["schema_version"]) is int and data["schema_version"] in (1, 2), "Unsupported profile schema")
    require(data.get("training_mode", "running") in {"running", "cycling", "swimming", "triathlon"}, "Invalid training mode")
    require(data.get("review_detail", "standard") in {"concise", "standard", "detailed"}, "Invalid review detail")
    zones = data.get("sport_zones", {})
    require(isinstance(zones, dict) and not set(zones) - SPORTS, "Invalid sport zones")
    for zone in zones.values():
        _zone(zone)
    facts = data.get("athlete_facts", {})
    require(isinstance(facts, dict) and not set(facts) - FACT_FIELDS, "Unsupported athlete fact")
    for name, value in facts.items():
        fact(value, name)
    if "active_injuries" in data:
        fact(data["active_injuries"], "active injury report")
    safety = data.get("safety_constraints", [])
    require(isinstance(safety, list) and len(safety) <= 100, "Invalid safety constraints")
    for constraint in safety:
        fact(constraint, "safety constraint")
    settings = data.get("sport_settings", {})
    require(isinstance(settings, dict) and not set(settings) - SPORTS, "Invalid sport settings")
    for setting in settings.values():
        fields(setting, {"available_days", "zones", "ftp_watts", "css_seconds_per_100m", "pool_length_m", "pool_length_unit", "swim_type"})
        if setting.get("available_days") is not None:
            require(isinstance(setting["available_days"], list) and len(set(setting["available_days"])) == len(setting["available_days"]) and all(type(item) is int and 0 <= item <= 6 for item in setting["available_days"]), "Invalid sport days")
        if setting.get("zones") is not None:
            _zone(setting["zones"])
        for key in ("ftp_watts", "css_seconds_per_100m", "pool_length_m"):
            if key in setting:
                fact(setting[key], key)
        if setting.get("pool_length_unit") is not None:
            require(setting["pool_length_unit"] in {"m", "yd"}, "Invalid pool unit")
        if setting.get("swim_type") is not None:
            require(setting["swim_type"] in {"lap_swimming", "open_water", "unknown"}, "Invalid swim type")
    prefs = data.get("preferences", {})
    require(isinstance(prefs, dict) and len(prefs) <= 50, "Invalid preferences")
    for key, value in prefs.items():
        text(key, "preference name", 128)
        if value is not None:
            text(value, "preference", 2000)
    communication = data.get("communication_preferences", {})
    fields(communication, {"style", "tone_rules", "coach_name", "athlete_name"})
    for value in communication.values():
        if value is not None:
            text(value, "communication preference", 4000)
    if "provenance" in data:
        provenance(data["provenance"])
    learning = data.get("baseline_learning", {})
    fields(learning, {"requested", "learn_hr_zones", "assessment_state", "notes", "evidence_refs", "review_triggers"})
    for name in ("requested", "learn_hr_zones"):
        if name in learning:
            require(type(learning[name]) is bool, "Invalid baseline request")
    if "assessment_state" in learning:
        require(learning["assessment_state"] in {"unknown", "provisional", "known", "manual"}, "Invalid baseline assessment state")
    if "notes" in learning:
        text(learning["notes"], "baseline request notes", 2000)
    for name in ("evidence_refs", "review_triggers"):
        if name in learning:
            require(isinstance(learning[name], list) and len(learning[name]) <= 50, "Invalid baseline references")
            for value in learning[name]:
                text(value, "baseline reference", 256)
    reconciliation = data.get("reconciliation")
    if reconciliation is not None:
        fields(reconciliation, {"status", "blockers", "source_hash", "mode_review_required", "legacy_settings", "original_fields"}, {"status", "blockers"})
        require(reconciliation["status"] in {"new", "complete", "blocked"}, "Invalid reconciliation status")
        require(isinstance(reconciliation["blockers"], list) and len(reconciliation["blockers"]) <= 100, "Invalid reconciliation blockers")
        for blocker in reconciliation["blockers"]:
            fields(blocker, {"code", "field", "message"}, {"code", "field", "message"})
            for value in blocker.values():
                text(value, "reconciliation blocker", 1000)
        require(reconciliation["status"] != "complete" or not reconciliation["blockers"], "Complete reconciliation cannot retain blockers")
        if "mode_review_required" in reconciliation:
            require(type(reconciliation["mode_review_required"]) is bool, "Invalid mode review flag")
        for name in ("legacy_settings", "original_fields"):
            value = reconciliation.get(name, {})
            if name == "legacy_settings":
                _legacy_settings(value)
            require(isinstance(value, dict) and len(value) <= 100, "Invalid preserved legacy facts")
            require(len(str(value)) <= 16000, "Preserved legacy facts exceed bound")
    return result


def validate_availability(data):
    fields(data, AVAILABILITY_FIELDS, {"timezone", "weekly_minutes"})
    validate_profile({"timezone": data["timezone"]})
    if "schema_version" in data:
        require(type(data["schema_version"]) is int and data["schema_version"] in {1, 2}, "Invalid availability schema")
    _minutes(data["weekly_minutes"])
    _exceptions(data.get("exceptions", {}))
    for name in ("sport_weekly_minutes", "sport_exceptions", "sport_windows"):
        value = data.get(name, {})
        require(isinstance(value, dict) and not set(value) - SPORTS, "Invalid sport availability")
        for settings in value.values():
            {"sport_weekly_minutes": _minutes, "sport_exceptions": _exceptions, "sport_windows": _windows}[name](settings)
    _windows(data.get("windows", []))
    preferred = data.get("preferred_long_days", {})
    require(isinstance(preferred, dict) and not set(preferred) - SPORTS, "Invalid long-session preference")
    for days in preferred.values():
        require(isinstance(days, list) and len(days) <= 7 and len(days) == len(set(days)) and all(type(item) is int and 0 <= item <= 6 for item in days), "Invalid preferred long days")
    if "provenance" in data:
        provenance(data["provenance"])
    return deepcopy(data)


def validate_report(data):
    fields(data, REPORT_FIELDS, {"date"})
    require(bool(set(data) & {"comment", "rpe", "felt_effort", "limiting_factor", "recovery", "fuel", "fluid", "gi_symptoms", "status"}), "A report needs an explicit observation or correction state")
    day(data["date"])
    if data.get("comment") is not None:
        text(data["comment"], "reported comment", 4000)
    if data.get("rpe") is not None:
        number(data["rpe"], "RPE", 1)
        require(data["rpe"] <= 10, "RPE exceeds 10")
    for key in ("session_id", "activity_id", "supersedes_id"):
        if data.get(key) is not None:
            text(data[key], key, 128)
    if "status" in data:
        require(data["status"] in {"active", "resolved", "unknown"}, "Invalid dated report state")
    if "topic" in data:
        text(data["topic"], "report topic", 128)
    for name in ("felt_effort", "limiting_factor", "recovery", "gi_symptoms"):
        if name in data:
            fact(data[name], name)
    for name, units in (("fuel", {"grams_carbohydrate", "gels", "unknown"}), ("fluid", {"millilitres", "unknown"})):
        if name in data:
            fact(data[name], name)
            require(data[name].get("unit") in units, "Explicit intake units are required")
            if data[name]["status"] == "known":
                require(type(data[name]["value"]) in (int, float) and data[name].get("basis") in {"total", "per_hour"}, "Intake needs an explicit total or per-hour basis")
    if "provenance" in data:
        provenance(data["provenance"])
    return deepcopy(data)


def new_profile(timezone, *, mode="advanced"):
    return validate_profile({"schema_version": 2, "timezone": timezone, "mode": mode, "active_injuries": {"status": "unknown", "value": None, "provenance": {"source": "explicit_new_setup"}}, "reconciliation": {"status": "new", "blockers": []}})


def workspace_readiness(tx, athlete_id, *, provider_configured=False):
    profiles = tx.list("profile", athlete_id, limit=2)
    availability = tx.list("availability", athlete_id, limit=2)
    blockers = []
    if len(profiles) != 1:
        blockers.append("profile_required")
    else:
        profile = profiles[0]["payload"]
        reconciliation = profile.get("reconciliation", {})
        if profile.get("schema_version") != 2 or reconciliation.get("status") not in {"new", "complete"}:
            blockers.append("profile_reconciliation_required")
        blockers += [item["code"] for item in reconciliation.get("blockers", [])]
        if reconciliation.get("mode_review_required"):
            blockers.append("mode_review_required")
    if len(availability) != 1:
        blockers.append("availability_required")
    if profiles and availability and profiles[0]["payload"].get("timezone") != availability[0]["payload"].get("timezone"):
        blockers.append("availability_timezone_mismatch")
    if not provider_configured:
        blockers.append("provider_not_configured")
    return {"stage": "m4_isolated_core", "ai_ready": not blockers, "cutover_ready": False, "requires_reconciliation": any("reconciliation" in item for item in blockers), "blockers": sorted(set(blockers)), "scope": "explicitly_configured_workspace_only"}


def preview_legacy_profile(markdown, *, settings=None):
    """Read-only mapping seam: defaults are not evidence; every original is retained."""
    from planning_engine import parse_profile
    settings = _legacy_settings(settings or {})
    text(markdown, "legacy profile", 64000)
    try:
        parsed = parse_profile(markdown)
    except ValueError as exc:
        placeholder = new_profile("UTC")
        blocker = {"code": "legacy_parser_requires_reconciliation", "field": "profile", "message": str(exc)[:1000]}
        placeholder["reconciliation"] = {"status": "blocked", "blockers": [blocker], "mode_review_required": True, "legacy_settings": settings, "source_hash": hashlib.sha256(markdown.encode()).hexdigest()}
        return {"profile": placeholder, "original": markdown, "parsed": {}, "blockers": [blocker], "cutover_ready": False}
    labels = {match.group(1): match.group(2).strip() for match in re.finditer(r"\*\*([^*\n]+):\*\*\s*([^\n]*)", markdown)}
    timezone = labels.get("Timezone", "UTC")
    mode = settings.get("mode", settings.get("COACH_PLANNING_MODE"))
    mapped_mode = "low_token" if mode in {"economical", "low_token"} else "advanced"
    invalid_mode = mode is not None and mode not in {"economical", "low_token", "advanced"}
    profile = new_profile(timezone, mode=mapped_mode)
    blockers = [{"code": "legacy_facts_require_review", "field": "profile", "message": "Review explicit mappings, availability/goals and unresolved source facts before coaching"}]
    if invalid_mode:
        blockers.append({"code": "invalid_legacy_mode", "field": "mode", "message": "Original explicit mode is invalid and retained; no cost mode was selected"})
    if "Timezone" not in labels:
        blockers.append({"code": "timezone_not_explicit", "field": "timezone", "message": "UTC is a preview placeholder, not an athlete-confirmed timezone"})
    profile["reconciliation"] = {"status": "blocked", "blockers": blockers, "source_hash": hashlib.sha256(markdown.encode()).hexdigest(), "mode_review_required": mode is None or invalid_mode, "legacy_settings": settings, "original_fields": deepcopy(parsed)}
    if invalid_mode:
        profile["mode"] = None
    profile["training_mode"] = parsed["training_mode"]
    profile["review_detail"] = parsed["review_detail"]
    profile["provenance"] = {"source": "legacy_profile", "source_hash": profile["reconciliation"]["source_hash"]}
    key_map = {"Age": ("age", "years"), "Weight": ("weight", "kg"), "Resting Heart Rate": ("resting_hr", "bpm"), "Max Heart Rate (MHR)": ("max_hr", "bpm"), "Lactate Threshold": ("lactate_threshold", None), "Sporting Background": ("sporting_background", None), "Last 12 Months": ("history_12_months", None), "2 years ago": ("history_previous", None), "Coach Name": ("coach_name", None), "Athlete Name": ("athlete_name", None), "Coaching Style": ("coaching_style", None)}
    profile["athlete_facts"] = {}
    for label, (key, unit) in key_map.items():
        if label not in labels:
            continue
        raw = labels[label]
        value = raw
        if unit:
            match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:" + unit + r")?", raw, re.I)
            if not match:
                blockers.append({"code": "unparsed_legacy_quantity", "field": key, "message": "Original value retained for explicit unit reconciliation"})
                continue
            value = float(match.group(1))
        profile["athlete_facts"][key] = {"status": "known", "value": value, "unit": unit, "provenance": {"source": "legacy_profile"}}
    if "Active Injuries" in labels:
        raw = labels["Active Injuries"]
        status = "none" if raw.lower() == "none" else "unknown" if raw.lower() in {"unknown", "not supplied"} else "known"
        profile["active_injuries"] = {"status": status, "value": raw if status == "known" else None, "provenance": {"source": "legacy_profile"}}
    profile["communication_preferences"] = {"tone_rules": parsed["communication_preferences"]} if parsed["communication_preferences"] else {}
    # Parsed goal/calendar/sport defaults remain in original_fields for review;
    # they are never silently asserted as confirmed canonical availability.
    return {"profile": validate_profile(profile), "parsed": deepcopy(parsed), "original": markdown, "blockers": deepcopy(blockers), "cutover_ready": False}


def _legacy_settings(settings):
    fields(settings, {"mode", "COACH_PLANNING_MODE", "provider", "models", "budgets"})
    for key in ("mode", "COACH_PLANNING_MODE", "provider"):
        if key in settings:
            text(settings[key], key, 128)
    if "provider" in settings:
        require(settings["provider"] in {"openai", "gemini", "anthropic", "offline"}, "Unsupported preserved provider")
    if "models" in settings:
        require(isinstance(settings["models"], list) and len(settings["models"]) <= 5, "Invalid preserved models")
        for model in settings["models"]:
            text(model, "preserved model", 128)
            require(not re.search(r"(?i)^(?:sk-|bearer\s)|api[_-]?key|secret|token=", model), "Credential-like preserved model value is prohibited")
    if "budgets" in settings:
        fields(settings["budgets"], {"daily_limit", "run_limit", "max_attempts", "input_chars", "input_tokens", "output_tokens"})
        for value in settings["budgets"].values():
            require(type(value) is int and value >= 0, "Invalid preserved budget")
    return deepcopy(settings)


def availability_capacity(settings, when, sport=None):
    weekday = date.fromisoformat(when).weekday()
    values = []
    base = settings.get("exceptions", {}).get(when, settings.get("weekly_minutes", {}).get(str(weekday)))
    if base is not None:
        values.append(base)
    if sport:
        specific = settings.get("sport_exceptions", {}).get(sport, {}).get(when, settings.get("sport_weekly_minutes", {}).get(sport, {}).get(str(weekday)))
        if specific is not None:
            values.append(specific)
    def intervals(rows):
        return [(time.fromisoformat(row["start"]), time.fromisoformat(row["end"])) for row in rows if row["weekday"] == weekday]
    windows = intervals(settings.get("windows", []))
    sport_windows = intervals(settings.get("sport_windows", {}).get(sport, [])) if sport else []
    if windows and sport_windows:
        windows = [(max(start, other_start), min(end, other_end)) for start, end in windows for other_start, other_end in sport_windows if max(start, other_start) < min(end, other_end)]
        if not windows:
            values.append(0)
    elif sport_windows:
        windows = sport_windows
    if windows:
        values.append(sum((end.hour * 60 + end.minute) - (start.hour * 60 + start.minute) for start, end in windows))
    return min(values) if values else None


def availability_session_capacity(settings, when, sport):
    capacity = availability_capacity(settings, when, sport)
    weekday = date.fromisoformat(when).weekday()
    def rows(values):
        return [(time.fromisoformat(row["start"]), time.fromisoformat(row["end"])) for row in values if row["weekday"] == weekday]
    global_windows = rows(settings.get("windows", []))
    specific = rows(settings.get("sport_windows", {}).get(sport, []))
    if global_windows and specific:
        windows = [(max(a,c),min(b,d)) for a,b in global_windows for c,d in specific if max(a,c)<min(b,d)]
        if not windows:
            return 0
    else:
        windows = specific or global_windows
    if windows:
        longest = max((end.hour*60+end.minute)-(start.hour*60+start.minute) for start,end in windows)
        return min(capacity, longest) if capacity is not None else longest
    return capacity
