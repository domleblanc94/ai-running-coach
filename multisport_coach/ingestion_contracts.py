"""Shared M3 saved-evidence vocabulary and bounded provider-free DTO validation."""
from copy import deepcopy
from enum import StrEnum
from itertools import groupby
import json
from .domain import DomainError, fields, number, require, text


class ContentAvailability(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    AVAILABLE = "available"
    PARTIAL = "partial"
    NOT_RECORDED = "not_recorded"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class FetchJobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    BLOCKED_AUTH = "blocked_auth"
    QUARANTINED = "quarantined"
    UNSUPPORTED = "unsupported"
    SUCCEEDED = "succeeded"
    FAILED_TERMINAL = "failed_terminal"
    CANCELLED = "cancelled"


CONTENT_STATES = frozenset(item.value for item in ContentAvailability)
JOB_STATES = frozenset(item.value for item in FetchJobState)
DETAIL_COMPONENTS = ("samples", "laps", "split_groups")
COMPONENT_LIMITS = {"samples": 50000, "laps": 1000, "split_groups": 1000}
PAGE_LIMIT = 200
RESPONSE_BYTES = 512 * 1024
NORMALIZED_BYTES = 32 * 1024 * 1024
SAMPLE_FIELDS = {"elapsed_seconds", "distance_m", "session_distance_m", "heart_rate_bpm", "speed_mps", "elevation_m", "cadence_rpm", "power_w", "channel_counts", "coverage_seconds", "timer_running_fraction", "moving_fraction", "moving_state", "timer_state", "gap", "source_index", "source_session_index", "association"}
LAP_FIELDS = {"ordinal", "start_elapsed_seconds", "start_distance_m", "distance_m", "session_distance_m", "duration_seconds", "timer_duration_seconds", "moving_duration_seconds", "heart_rate_bpm", "max_heart_rate_bpm", "source_index", "elevation_gain_m", "elevation_loss_m", "speed_mps", "power_w", "cadence_rpm", "source_session_index"}
SPLIT_FIELDS = LAP_FIELDS | {"split_count", "split_type"}
ZONE_FIELDS = {"activity_recorded_bounds", "current_at_sync_bounds", "provider_zone_seconds", "computed_occupancy"}
ROW_FIELDS = {"samples": SAMPLE_FIELDS, "laps": LAP_FIELDS, "split_groups": SPLIT_FIELDS}


def _json_size(value, maximum, label):
    try:
        size = len(json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8"))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise DomainError("invalid_input", f"Invalid {label}") from None
    require(size <= maximum, f"{label} exceeds bounded size")


def _optional_text(data, key, maximum=256):
    if data.get(key) is not None:
        text(data[key], key, maximum)


def source_identity(value):
    fields(value, {"provider", "account_scope", "source_activity_id", "source", "metrics_source", "stream_source"}, {"provider", "account_scope", "source_activity_id", "source"})
    for key in ("provider", "account_scope", "source_activity_id", "source"):
        text(value[key], key, 256)
    for key in ("metrics_source", "stream_source"):
        _optional_text(value, key)
    return deepcopy(value)


def _count(value, label):
    require(type(value) is int and value >= 0, f"Invalid {label}")


def _component(value, name, rows):
    allowed = {"availability", "missing_reason", "source", "units", "field_coverage", "parse_complete", "capability_supported"}
    fields(value, allowed, {"availability", "source"})
    require(value["availability"] in CONTENT_STATES, "Invalid content availability")
    text(value["source"], "component source", 256)
    _optional_text(value, "missing_reason", 1000)
    for key in ("parse_complete", "capability_supported"):
        if key in value:
            require(type(value[key]) is bool, f"Invalid {key}")
    if value["availability"] == "not_recorded":
        require(value.get("parse_complete") is True and value.get("capability_supported") is True, "Known absence requires a supported complete parse")
    if rows:
        require(value["availability"] in {"available", "partial"}, "Content rows require available or partial state")
    elif value["availability"] == "available":
        require(False, "An available empty component must state known absence or uncertainty")
    allowed_fields = ROW_FIELDS.get(name, ZONE_FIELDS)
    units = value.get("units", {})
    require(isinstance(units, dict) and not set(units) - allowed_fields, "Invalid component unit fields")
    for unit in units.values():
        text(unit, "unit", 128)
    coverage = value.get("field_coverage", {})
    require(isinstance(coverage, dict) and not set(coverage) - allowed_fields, "Invalid field coverage")
    for item in coverage.values():
        fields(item, {"availability", "known_count", "missing_count"}, {"availability", "known_count", "missing_count"})
        require(item["availability"] in CONTENT_STATES, "Invalid field availability")
        _count(item["known_count"], "known count")
        if item["missing_count"] is not None:
            _count(item["missing_count"], "missing count")
        if item["availability"] == "not_recorded":
            require(value.get("parse_complete") is True and value.get("capability_supported") is True, "Known field absence requires supported complete parse")
    return dict(deepcopy(value), units=deepcopy(units), field_coverage=deepcopy(coverage))


def _row(value, component):
    fields(value, ROW_FIELDS[component])
    if component == "samples":
        require("elapsed_seconds" in value, "Samples require elapsed bucket time")
    for key, item in value.items():
        if item is None:
            continue
        if key == "channel_counts":
            require(isinstance(item, dict) and len(item) <= len(SAMPLE_FIELDS) and not set(item) - (SAMPLE_FIELDS - {"channel_counts"}), "Invalid channel counts")
            for count in item.values():
                _count(count, "channel count")
        elif key == "gap":
            require(type(item) is bool, "Invalid gap flag")
        elif key in {"moving_state", "timer_state"}:
            choices = {"moving", "paused", "mixed", "unknown"} if key == "moving_state" else {"running", "paused", "mixed", "unknown"}
            require(item in choices, "Invalid observation state")
        elif key == "association":
            require(item in {"recorded_session", "unassociated_boundary", "mixed_unknown"}, "Invalid sample association")
        elif key == "split_type":
            text(item, key, 64)
        else:
            number(item, key, -20000 if key == "elevation_m" else 0)
            if key.endswith("fraction"):
                require(item <= 1, "Invalid observation fraction")
            if key in {"ordinal", "source_index", "source_session_index", "split_count"}:
                require(type(item) is int, "Indices/counts must be integers")
    return deepcopy(value)


def _zone_snapshot(value):
    fields(value, {"scope", "source", "unit", "boundaries", "method", "sport", "captured_at", "effective_at", "missing_reason", "source_session_index"}, {"scope", "source", "unit", "boundaries"})
    require(value["scope"] in {"activity_recorded", "garmin_current_at_sync"}, "Invalid zone snapshot scope")
    require(value["unit"] == "bpm", "Invalid HR boundary unit")
    text(value["source"], "zone source", 256)
    require(isinstance(value["boundaries"], list) and len(value["boundaries"]) <= 20, "Invalid zone bounds")
    for bound in value["boundaries"]:
        fields(bound, {"zone", "min_bpm", "max_bpm"}, {"zone", "min_bpm", "max_bpm"})
        _count(bound["zone"], "zone")
        for key in ("min_bpm", "max_bpm"):
            if bound[key] is not None:
                number(bound[key], key)
        if bound["min_bpm"] is not None and bound["max_bpm"] is not None:
            require(bound["min_bpm"] <= bound["max_bpm"], "Descending zone bounds")
    for key in ("method", "sport", "captured_at", "effective_at", "missing_reason"):
        _optional_text(value, key)
    if value.get("source_session_index") is not None:
        _count(value["source_session_index"], "zone session index")
    return deepcopy(value)


def _zone_duration(value, snapshots):
    fields(value, {"scope", "source", "unit", "values", "method", "zone_snapshot_index", "coverage_seconds", "total_seconds", "missing_reason", "source_session_index"}, {"scope", "source", "unit", "values"})
    require(value["scope"] in {"provider_recorded", "computed_occupancy"}, "Invalid zone duration scope")
    require(value["unit"] == "seconds", "Invalid zone duration unit")
    text(value["source"], "zone source", 256)
    require(isinstance(value["values"], dict) and len(value["values"]) <= 20, "Invalid zone values")
    for key, item in value["values"].items():
        text(key, "zone label", 32)
        if item is not None:
            number(item, "zone seconds")
    for key in ("zone_snapshot_index", "source_session_index"):
        if value.get(key) is not None:
            _count(value[key], key)
    if value.get("zone_snapshot_index") is not None:
        require(value["zone_snapshot_index"] < len(snapshots), "Missing referenced zone snapshot")
    for key in ("coverage_seconds", "total_seconds"):
        if value.get(key) is not None:
            number(value[key], key)
    for key in ("method", "missing_reason"):
        _optional_text(value, key)
    if value["scope"] == "computed_occupancy":
        require(bool(value.get("method")) and value.get("zone_snapshot_index") is not None, "Computed occupancy needs its own method/version and explicit boundary snapshot")
    if value.get("zone_snapshot_index") is not None:
        snapshot = snapshots[value["zone_snapshot_index"]]
        if snapshot.get("source_session_index") is not None and value.get("source_session_index") is not None:
            require(snapshot["source_session_index"] == value["source_session_index"], "Zone duration and boundary session scopes differ")
    return deepcopy(value)


def _normalize_detail(payload):
    """Validate/copy normalized evidence, never infer absent quantities or physiology."""
    _json_size(payload, NORMALIZED_BYTES, "normalized detail")
    fields(payload, {"schema_version", "source_identity", "source_hash", "normalizer_version", "components", *DETAIL_COMPONENTS, "zone_snapshots", "zone_durations", "relationships", "metadata"}, {"schema_version", "source_identity", "source_hash", "normalizer_version", "components", *DETAIL_COMPONENTS, "zone_snapshots", "zone_durations", "relationships", "metadata"})
    require(payload["schema_version"] == 1 and type(payload["schema_version"]) is int, "Unsupported detail schema")
    identity = source_identity(payload["source_identity"])
    text(payload["source_hash"], "source hash", 128)
    text(payload["normalizer_version"], "normalizer version", 128)
    fields(payload["components"], {*DETAIL_COMPONENTS, "zones"}, {*DETAIL_COMPONENTS, "zones"})
    result = {"schema_version": 1, "source_identity": identity, "source_hash": payload["source_hash"], "normalizer_version": payload["normalizer_version"], "components": {}}
    for name in DETAIL_COMPONENTS:
        rows = payload[name]
        require(isinstance(rows, list) and len(rows) <= COMPONENT_LIMITS[name], "Detail component count exceeds bound")
        result[name] = [_row(row, name) for row in rows]
        if name == "samples":
            times = [row["elapsed_seconds"] for row in rows]
            require(all(value is not None for value in times) and times == sorted(times), "Sample elapsed times must not decrease")
            for elapsed, observation_group in groupby(rows, key=lambda row: row["elapsed_seconds"]):
                boundary = list(observation_group)
                if len(boundary) == 1:
                    continue
                require(all(row.get("association") == "unassociated_boundary" and row.get("source_session_index") is None and type(row.get("source_index")) is int for row in boundary), "Duplicate elapsed observations require explicitly unassociated boundary provenance")
                require(len({row["source_index"] for row in boundary}) == len(boundary), "Duplicate boundary source indices")
        result["components"][name] = _component(payload["components"][name], name, rows)
    snapshots = payload["zone_snapshots"]
    durations = payload["zone_durations"]
    require(isinstance(snapshots, list) and len(snapshots) <= 20 and isinstance(durations, list) and len(durations) <= 100, "Zone count exceeds bound")
    result["zone_snapshots"] = [_zone_snapshot(item) for item in snapshots]
    result["zone_durations"] = [_zone_duration(item, snapshots) for item in durations]
    result["components"]["zones"] = _component(payload["components"]["zones"], "zones", snapshots + durations)
    relationships = payload["relationships"]
    require(isinstance(relationships, list) and len(relationships) <= 100, "Relationship count exceeds bound")
    result["relationships"] = []
    for relation in relationships:
        fields(relation, {"kind", "index", "source_session_index", "sport", "start_elapsed_seconds", "end_elapsed_seconds", "distance_m", "duration_seconds", "timer_duration_seconds", "availability", "missing_reason"}, {"kind", "index", "availability"})
        require(relation["kind"] in {"parent", "leg", "transition"} and relation["availability"] in CONTENT_STATES, "Invalid session relationship")
        _count(relation["index"], "relationship index")
        if relation.get("source_session_index") is not None:
            _count(relation["source_session_index"], "relationship source session index")
        if relation.get("start_elapsed_seconds") is not None and relation.get("end_elapsed_seconds") is not None:
            require(relation["start_elapsed_seconds"] <= relation["end_elapsed_seconds"], "Reversed session relationship interval")
        for key in ("source_session_index", "start_elapsed_seconds", "end_elapsed_seconds", "distance_m", "duration_seconds", "timer_duration_seconds"):
            if relation.get(key) is not None:
                number(relation[key], key)
        for key in ("sport", "missing_reason"):
            _optional_text(relation, key)
        result["relationships"].append(deepcopy(relation))
    metadata = payload["metadata"]
    fields(metadata, {"sport", "activity_start_utc", "recorded_at", "bucket_seconds", "time_basis", "distance_basis", "source_format", "session_structure", "limitations", "coverage", "summary_metrics"})
    _json_size(metadata, 32 * 1024, "detail metadata")
    for key in ("sport", "activity_start_utc", "recorded_at", "time_basis", "distance_basis", "source_format"):
        _optional_text(metadata, key)
    if metadata.get("bucket_seconds") is not None:
        number(metadata["bucket_seconds"], "bucket seconds", 0.001)
    if "session_structure" in metadata:
        require(metadata["session_structure"] in {"single_session", "multisession_complete", "multisession_partial", "unknown"}, "Invalid session structure")
    if "limitations" in metadata:
        require(isinstance(metadata["limitations"], list) and len(metadata["limitations"]) <= 100, "Invalid limitations")
        for item in metadata["limitations"]:
            text(item, "limitation", 1000)
    # Coverage is counts/flags only; never a raw provider payload or location channel.
    if "coverage" in metadata:
        require(isinstance(metadata["coverage"], dict) and len(metadata["coverage"]) <= 100, "Invalid metadata coverage")
        for key, value in metadata["coverage"].items():
            text(key, "coverage field", 128)
            require(key.lower() not in {"gps", "latitude", "longitude", "lat", "lon", "coordinates", "raw"}, "Location/raw coverage fields are prohibited")
            require(value is None or type(value) in (str, bool, int, float), "Coverage values must be bounded scalar metadata")
            if isinstance(value, str):
                require(len(value) <= 1000, "Coverage metadata too long")
    result["metadata"] = deepcopy(metadata)
    if "summary_metrics" in metadata:
        result["metadata"]["summary_metrics"] = normalize_summary(metadata["summary_metrics"])
    return result


def normalize_detail(payload):
    """Return one validated independent DTO, with stable input-error semantics."""
    try:
        return _normalize_detail(payload)
    except DomainError:
        raise
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        raise DomainError("invalid_input", "Malformed normalized detail") from None


SUMMARY_NUMBERS = {"distance_m", "elevation_gain_m", "elevation_loss_m", "elapsed_duration_seconds", "timer_duration_seconds", "moving_duration_seconds", "duration_seconds", "avg_heart_rate_bpm", "max_heart_rate_bpm", "avg_power_w", "normalized_power_w", "training_load", "elapsed_time_s", "moving_time_s", "timer_duration_s", "avg_heartrate", "max_heartrate", "avg_watts", "weighted_avg_watts"}
SUMMARY_TEXT = {"source_type", "type", "normalized_type", "sub_sport", "sport", "start_time", "start_date", "source_start_date_utc", "source", "metrics_source", "stream_source", "provider", "account_scope", "source_activity_id", "name", "description"}
SUMMARY_FIELDS = SUMMARY_NUMBERS | SUMMARY_TEXT | {"coverage"}


def normalize_summary(payload):
    """Validate allowed saved summary metrics without merging elapsed/timer/moving."""
    try:
        _json_size(payload, 32 * 1024, "activity summary")
        fields(payload, SUMMARY_FIELDS, {"source"})
        for key, value in payload.items():
            if value is None:
                continue
            if key in SUMMARY_NUMBERS:
                number(value, key)
            elif key in SUMMARY_TEXT:
                text(value, key, 2000 if key == "description" else 256)
            elif key == "coverage":
                require(isinstance(value, dict) and len(value) <= 100, "Invalid summary coverage")
                for name, item in value.items():
                    text(name, "coverage field", 128)
                    require(name.lower() not in {"gps", "latitude", "longitude", "lat", "lon", "coordinates", "raw"}, "Location/raw coverage is prohibited")
                    require(item is None or type(item) in (str, bool, int, float), "Summary coverage must contain bounded scalars")
                    if isinstance(item, str):
                        require(len(item) <= 1000, "Summary coverage too long")
        return deepcopy(payload)
    except DomainError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise DomainError("invalid_input", "Malformed activity summary") from None
