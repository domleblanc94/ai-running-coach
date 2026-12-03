"""Shared M5 explicit reported outcome and presentation-query contracts."""
from copy import deepcopy
from datetime import date
from .domain import SPORTS, DomainError, day, fields, ids, number, require, text

TRAINING_SCHEMA_VERSION = 1
COMPLETIONS = frozenset({"unconfirmed", "completed", "shortened", "modified", "skipped"})
DISPOSITIONS = frozenset({"scheduled", "moved", "swapped"})
LINK_ROLES = frozenset({"whole", "component", "shared"})
TRAINING_QUERY_LIMIT = 200
CANDIDATE_VERSION = "date-sport-candidates-1"


def _head(value):
    if value is not None:
        text(value, "expected outcome ID", 128)


def normalize_link(link):
    fields(link, {"activity_id", "role", "exclusive", "detail_set_id", "source_session_index", "elapsed_range", "allocation"}, {"activity_id", "role", "exclusive"})
    text(link["activity_id"], "activity ID", 128)
    require(link["role"] in LINK_ROLES and type(link["exclusive"]) is bool, "Invalid reported link role")
    if link.get("detail_set_id") is not None:
        text(link["detail_set_id"], "detail set ID", 128)
    if link.get("source_session_index") is not None:
        require(type(link["source_session_index"]) is int and link["source_session_index"] >= 0 and bool(link.get("detail_set_id")), "Source-session component needs an immutable detail reference")
    if link.get("elapsed_range") is not None:
        value = link["elapsed_range"]
        fields(value, {"start_seconds", "end_seconds"}, {"start_seconds", "end_seconds"})
        number(value["start_seconds"], "range start")
        number(value["end_seconds"], "range end")
        require(value["end_seconds"] > value["start_seconds"] and bool(link.get("detail_set_id")), "Measured elapsed range needs immutable detail and positive span")
    if link.get("allocation") is not None:
        fields(link["allocation"], {"fraction"}, {"fraction"})
        number(link["allocation"]["fraction"], "explicit allocation fraction")
        require(0 < link["allocation"]["fraction"] <= 1 and link["role"] == "shared", "Allocation is a positive shared fraction only")
    if link["role"] == "whole":
        require(link["exclusive"] and not any(link.get(key) is not None for key in ("detail_set_id", "source_session_index", "elapsed_range", "allocation")), "Whole recording claim must be exclusive without component/allocation fields")
    elif link["role"] == "component":
        require(link["exclusive"] and bool(link.get("detail_set_id")) and (link.get("source_session_index") is not None or link.get("elapsed_range") is not None), "Exclusive component claim needs recorded component/range evidence")
    else:
        require(not link["exclusive"], "Shared association cannot assert exclusive ownership")
    return deepcopy(link)


def _base(payload, required, optional=()):
    fields(payload, set(required) | set(optional) | {"reported", "experienced_date", "comment", "correction_reason"}, set(required) | {"reported", "experienced_date"})
    require(payload["reported"] is True, "This command records explicitly reported athlete input")
    text(payload["id"], "event/group ID", 100)
    if payload["experienced_date"] is not None:
        day(payload["experienced_date"])
    for name in ("comment", "correction_reason"):
        if payload.get(name) is not None:
            text(payload[name], name, 2000)


def normalize_confirmation(payload):
    _base(payload, {"id", "session_id", "session_revision", "expected_outcome_id", "completion", "links", "report_ids"}, {"actual_sport", "refresh_observations"})
    text(payload["session_id"], "session ID", 128)
    require(type(payload["session_revision"]) is int and payload["session_revision"] > 0, "Invalid session revision")
    _head(payload["expected_outcome_id"])
    require(payload["completion"] in COMPLETIONS, "Invalid explicit completion")
    require(isinstance(payload["links"], list) and len(payload["links"]) <= 20, "Reported links exceed bound")
    result = deepcopy(payload)
    if "refresh_observations" in payload:
        require(type(payload["refresh_observations"]) is bool, "Invalid explicit observation refresh")
    result["links"] = [normalize_link(link) for link in payload["links"]]
    require(len({(link["activity_id"], link.get("detail_set_id"), link.get("source_session_index"), (link["elapsed_range"]["start_seconds"], link["elapsed_range"]["end_seconds"]) if link.get("elapsed_range") else None) for link in result["links"]}) == len(result["links"]), "Duplicate reported recording/component link")
    ids(payload["report_ids"])
    if payload["completion"] in {"unconfirmed", "skipped"}:
        require(not payload["links"], "Unconfirmed/skipped events cannot assert performed activity links")
    if payload["completion"] == "skipped":
        require(bool(payload["report_ids"]), "Skipped requires an explicit athlete report")
    if payload["completion"] == "unconfirmed" and payload["expected_outcome_id"] is not None:
        require(bool(payload.get("correction_reason") or payload.get("comment") or payload["report_ids"]), "Unconfirmation requires an explicit correction reason/report")
    if payload.get("actual_sport") is not None:
        require(payload["actual_sport"] in SPORTS, "Invalid reported actual sport")
    return result


def normalize_move(payload):
    _base(payload, {"id", "session_id", "session_revision", "expected_outcome_id", "from_date", "to_date"})
    text(payload["session_id"], "session ID", 128)
    require(type(payload["session_revision"]) is int and payload["session_revision"] > 0, "Invalid session revision")
    _head(payload["expected_outcome_id"])
    day(payload["from_date"])
    day(payload["to_date"])
    require(payload["from_date"] != payload["to_date"], "Move needs different dates")
    return deepcopy(payload)


def normalize_swap(payload):
    _base(payload, {"id", "left", "right"})
    for side in ("left", "right"):
        item = payload[side]
        fields(item, {"session_id", "session_revision", "expected_outcome_id", "from_date", "to_date"}, {"session_id", "session_revision", "expected_outcome_id", "from_date", "to_date"})
        text(item["session_id"], "session ID", 128)
        require(type(item["session_revision"]) is int and item["session_revision"] > 0, "Invalid swap session revision")
        _head(item["expected_outcome_id"])
        day(item["from_date"])
        day(item["to_date"])
    left, right = payload["left"], payload["right"]
    require(left["session_id"] != right["session_id"] and left["from_date"] != right["from_date"] and left["to_date"] == right["from_date"] and right["to_date"] == left["from_date"], "Swap must exchange two different dates while preserving both session identities")
    return deepcopy(payload)


def normalize_chart_spec(spec):
    fields(spec, {"scope", "plan_id", "plan_revision", "from", "through", "sport", "metric", "grouping", "distance_unit", "time_basis"}, {"scope"})
    require(spec["scope"] in {"week", "plan"}, "Unsupported training comparison scope")
    result = {"sport": "all", "metric": "distance", "grouping": "week", "distance_unit": "km", "time_basis": "elapsed", **deepcopy(spec)}
    require(result["sport"] in SPORTS | {"all", "rest"} and result["metric"] in {"distance", "duration", "garmin_load"} and result["grouping"] in {"day", "week"}, "Unsupported chart metric/sport/grouping")
    require(result["distance_unit"] in {"m", "km", "mi"} and result["time_basis"] in {"elapsed", "timer", "moving"}, "Unsupported chart units/time basis")
    if result["scope"] == "plan":
        text(result.get("plan_id"), "plan ID", 128)
        require("from" not in result and "through" not in result, "Full-plan comparison cannot silently clip dates")
        if "plan_revision" in result:
            require(type(result["plan_revision"]) is int and result["plan_revision"] > 0, "Invalid requested plan revision")
    else:
        require("plan_id" not in result and "plan_revision" not in result, "Week scope uses explicit dates")
        day(result.get("from"))
        day(result.get("through"))
        span = (date.fromisoformat(result["through"]) - date.fromisoformat(result["from"])).days
        require(0 <= span <= 365, "Training comparison range must be at most 366 days")
    return result


def activity_is_eligible(record):
    from source_policy import approved_activity_source
    payload = record.get("payload", record)
    return payload.get("account_scope") not in {None, "", "legacy-unbound"} and approved_activity_source(payload.get("source")) and all(payload.get(name) is None or approved_activity_source(payload[name]) for name in ("metrics_source", "stream_source"))


def activity_local_date(start_time, start_date, timezone):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        if isinstance(start_time, str):
            value = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            if value.tzinfo is not None:
                return value.astimezone(ZoneInfo(timezone)).date().isoformat()
        return date.fromisoformat(start_date[:10]).isoformat() if isinstance(start_date, str) else None
    except (ValueError, TypeError):
        return None


def source_sql(alias="r"):
    require(alias in {"r", "ar", "r2"}, "Internal source SQL alias is fixed")
    def approved(name):
        value = f"json_extract({alias}.payload,'$.{name}')"
        return f"({value}='garmin_personal' OR {value} GLOB 'local:*')"
    result = approved("source") + f" AND json_extract({alias}.payload,'$.account_scope') IS NOT NULL AND json_extract({alias}.payload,'$.account_scope') NOT IN ('','legacy-unbound')"
    for name in ("metrics_source", "stream_source"):
        result += f" AND (json_extract({alias}.payload,'$.{name}') IS NULL OR {approved(name)})"
    return result


def report_applies_to(payload, session_id, activity_ids):
    if payload.get("session_id") not in {None, session_id}:
        return False
    return payload.get("session_id") == session_id or payload.get("activity_id") is None or payload["activity_id"] in set(activity_ids)
