"""Extended FIT adapter preserving the 1.7 parser API and excluding location."""
from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from io import BytesIO
from zipfile import ZipFile, BadZipFile

from garmin_fit import (MAX_ARCHIVE_BYTES, MAX_FIT_BYTES, MAX_FRAMES,
                        MAX_MESSAGES, MAX_RECORDS, MAX_DURATION_S, numeric,
                        project_messages)

NORMALIZER_VERSION = "fit-extended-1"
SAMPLE_UNITS = {"elapsed_seconds": "seconds", "distance_m": "metres", "session_distance_m": "metres",
                "heart_rate_bpm": "bpm", "speed_mps": "metres_per_second", "elevation_m": "metres",
                "cadence_rpm": "rpm", "power_w": "watts", "timer_running_fraction": "dimensionless", "moving_fraction": "dimensionless"}
LAP_UNITS = {"start_elapsed_seconds": "seconds", "start_distance_m": "metres", "distance_m": "metres",
             "duration_seconds": "seconds", "timer_duration_seconds": "seconds", "moving_duration_seconds": "seconds",
             "heart_rate_bpm": "bpm", "elevation_gain_m": "metres", "elevation_loss_m": "metres"}
# GPS and arbitrary provider extensions never enter even temporary projections.
ALLOWLIST = {
    "record": {"timestamp", "distance", "altitude", "enhanced_altitude", "heart_rate", "speed", "enhanced_speed", "cadence", "power"},
    "event": {"timestamp", "event", "event_type"},
    "lap": {"message_index", "start_time", "timestamp", "total_distance", "total_elapsed_time", "total_timer_time", "total_moving_time", "total_ascent", "total_descent", "avg_heart_rate"},
    "session": {"message_index", "start_time", "timestamp", "sport", "sub_sport", "total_elapsed_time", "total_timer_time", "total_distance", "time_in_hr_zone"},
    "activity": {"num_sessions", "total_timer_time", "type"},
    "time_in_zone": {"reference_mesg", "reference_index", "time_in_hr_zone", "hr_zone_high_boundary"},
    "hr_zone": {"message_index", "high_bpm"},
    "zones_target": {"hr_calc_type", "max_heart_rate", "threshold_heart_rate"},
}


def decode_archive(content):
    if not isinstance(content, bytes) or len(content) > MAX_ARCHIVE_BYTES:
        raise ValueError("Source archive exceeds size limit")
    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            fits = [item for item in members if item.filename.lower().endswith(".fit") and not item.is_dir()]
            if len(members) > 16 or len(fits) != 1 or sum(item.file_size for item in members) > MAX_FIT_BYTES:
                raise ValueError("Archive must contain one bounded FIT")
            if fits[0].flag_bits & 1:
                raise ValueError("Encrypted FIT unsupported")
            with archive.open(fits[0]) as stream:
                raw = stream.read(MAX_FIT_BYTES + 1)
            if len(raw) > MAX_FIT_BYTES:
                raise ValueError("FIT size limit exceeded")
    except (BadZipFile, RuntimeError, OSError) as error:
        raise ValueError("Invalid source archive") from error
    import fitdecode
    messages = []
    try:
        with fitdecode.FitReader(BytesIO(raw), check_crc=fitdecode.CrcCheck.RAISE,
                                 error_handling=fitdecode.ErrorHandling.RAISE) as reader:
            for count, frame in enumerate(reader):
                if count > MAX_FRAMES:
                    raise ValueError("FIT frame limit exceeded")
                if frame.frame_type != fitdecode.FIT_FRAME_DATA or frame.name not in ALLOWLIST:
                    continue
                messages.append((frame.name, {field.name: field.value for field in frame.fields if field.name in ALLOWLIST[frame.name]}))
                if len(messages) > MAX_MESSAGES:
                    raise ValueError("FIT message limit exceeded")
    except Exception as error:
        raise ValueError("FIT parse failed; previous valid detail retained") from error
    return messages


def _component(rows, *, units=None, supported=True, complete=True):
    return {"availability": "available" if rows else "not_recorded" if complete and supported else "unsupported" if not supported else "unknown",
            "source": "garmin_personal", "units": units or {}, "field_coverage": {},
            "parse_complete": complete, "capability_supported": supported}


def normalize_archive(content, source_identity, *, normalizer_version=NORMALIZER_VERSION):
    return normalize_messages(decode_archive(content), source_identity,
                              source_hash=hashlib.sha256(content).hexdigest(), normalizer_version=normalizer_version)


def normalize_messages(messages, source_identity, *, source_hash, normalizer_version=NORMALIZER_VERSION):
    """Project sanitized messages; synthetic fixtures exercise this pure seam."""
    from ..ingestion_contracts import normalize_detail
    # The public pure seam also strips arbitrary fixture/provider extensions.
    messages = [(name, {key: value for key, value in values.items() if key in ALLOWLIST[name]})
                for name, values in messages if name in ALLOWLIST and isinstance(values, dict)]
    if len(messages) > MAX_MESSAGES:
        raise ValueError("FIT message limit exceeded")
    sessions = [value for name, value in messages if name == "session"]
    if not 1 <= len(sessions) <= 100:
        raise ValueError("Missing or oversized session structure")
    base = {"schema_version": 1, "source_identity": dict(source_identity),
            "source_hash": source_hash, "normalizer_version": normalizer_version,
            "components": {}, "samples": [], "laps": [], "split_groups": [],
            "zone_snapshots": [], "zone_durations": [], "relationships": [],
            "metadata": {"source_format": "fit", "bucket_seconds": 30,
                         "time_basis": "elapsed_bucket_start", "distance_basis": "last_cumulative_sample",
                         "limitations": [], "coverage": {}}}
    if len(sessions) > 1:
        # Preserve ordered parent/leg/transition observations, but do not relabel
        # old single-session math as verified multisession sensor evidence.
        starts = [session.get("start_time") for session in sessions]
        if not all(isinstance(value, datetime) for value in starts):
            raise ValueError("Multisession start times missing")
        sessions.sort(key=lambda value: value["start_time"])
        origin = sessions[0]["start_time"]
        relationships = [{"kind": "parent", "index": 0, "sport": "other", "availability": "partial"}]
        sport_map = {"running": "running", "cycling": "cycling", "swimming": "swimming"}
        for index, session in enumerate(sessions):
            start = (session["start_time"] - origin).total_seconds()
            duration = numeric(session.get("total_elapsed_time"))
            if start < 0 or duration is None or duration < 0 or start + duration > MAX_DURATION_S:
                raise ValueError("Invalid multisession interval")
            sport = session.get("sport")
            relationships.append({"kind": "transition" if sport == "transition" else "leg", "index": index,
                                  "source_session_index": session.get("message_index", index),
                                  "sport": sport_map.get(sport, "other"), "start_elapsed_seconds": start,
                                  "end_elapsed_seconds": start + duration, "duration_seconds": duration,
                                  "timer_duration_seconds": numeric(session.get("total_timer_time")),
                                  "distance_m": numeric(session.get("total_distance")), "availability": "available"})
        base["relationships"] = relationships
        base["metadata"]["distance_basis"] = "component_local_last_cumulative_no_parent_offset"
        base["metadata"]["session_structure"] = "multisession_partial"
        base["metadata"]["coverage"] = {"parent_distance_basis": "unknown", "timer_sample_scope": "unknown"}
        base["metadata"]["limitations"] = ["Sample distance is component-local; no inferred cumulative offset. Global timer evidence is not physical movement or per-leg timer association."]
        for component in ("samples", "laps", "split_groups", "zones"):
            base["components"][component] = _component([], supported=False, complete=False)
        # Preserve per-session distance resets as local measurements. No parent
        # cumulative offset is inferred from a prior leg's missing total.
        overlap = any(left["end_elapsed_seconds"] > right["start_elapsed_seconds"]
                      for left, right in zip(relationships[1:], relationships[2:]))
        contiguous = all(left["end_elapsed_seconds"] == right["start_elapsed_seconds"]
                         for left, right in zip(relationships[1:], relationships[2:]))
        source_records = [value for name, value in messages if name == "record" and isinstance(value.get("timestamp"), datetime)]
        boundaries = {session["start_time"] for session in sessions[1:]}
        ambiguous_times = {stamp for stamp in boundaries if sum(record["timestamp"] == stamp for record in source_records) > 1}
        boundary_observations = []
        for source_index, record in enumerate(source_records):
            if record["timestamp"] in ambiguous_times:
                boundary_observations.append({"elapsed_seconds": (record["timestamp"] - origin).total_seconds(),
                                              "source_index": source_index, "session_distance_m": numeric(record.get("distance")),
                                              "association": "unassociated_boundary", "distance_m": None,
                                              "heart_rate_bpm": numeric(record.get("heart_rate")),
                                              "power_w": numeric(record.get("power")), "cadence_rpm": numeric(record.get("cadence"))})
        projected_sessions = 0
        if not overlap:
            for index, session in enumerate(sessions):
                start = session["start_time"]
                end_seconds = numeric(session["total_elapsed_time"])
                source_index = session.get("message_index", index)
                scoped = [("session", session)]
                for name, value in messages:
                    if name == "record" and isinstance(value.get("timestamp"), datetime):
                        if value["timestamp"] in ambiguous_times:
                            continue
                        elapsed = (value["timestamp"] - start).total_seconds()
                        if 0 <= elapsed < end_seconds or index == len(sessions) - 1 and elapsed == end_seconds:
                            scoped.append((name, value))
                    elif name == "lap" and isinstance(value.get("start_time"), datetime):
                        if 0 <= (value["start_time"] - start).total_seconds() < end_seconds:
                            scoped.append((name, value))
                    elif name == "time_in_zone" and value.get("reference_mesg") in ("session", 18) and value.get("reference_index") == source_index:
                        scoped.append((name, dict(value, reference_index=0)))
                    # Unscoped timer/zone config records cannot establish which
                    # leg they belong to. Leave those observations unknown.
                if not any(name == "record" for name, _ in scoped):
                    continue
                detail = normalize_messages(scoped, source_identity, source_hash=source_hash,
                                            normalizer_version=normalizer_version)
                projected_sessions += 1
                offset = (start - origin).total_seconds()
                for sample in detail["samples"]:
                    if sample["elapsed_seconds"] == end_seconds and sample["gap"] and sample.get("distance_m") is None:
                        continue  # empty generated end bucket, no source observation
                    elapsed = sample["elapsed_seconds"] + offset
                    if sample["elapsed_seconds"] == 0 and start in ambiguous_times:
                        observed = [(value["timestamp"] - origin).total_seconds() for name, value in scoped if name == "record" and 0 <= (value["timestamp"] - start).total_seconds() < 30]
                        if observed:
                            elapsed = min(observed)  # shorten bin at actual first observation
                            base["metadata"]["coverage"]["boundary_bins_shortened"] = True
                    base["samples"].append(dict(sample, elapsed_seconds=elapsed,
                                                 session_distance_m=sample.get("distance_m"), distance_m=None,
                                                 source_session_index=source_index, association="recorded_session"))
                for lap in detail["laps"]:
                    base["laps"].append(dict(lap, ordinal=len(base["laps"]),
                                              start_elapsed_seconds=lap["start_elapsed_seconds"] + offset if lap.get("start_elapsed_seconds") is not None else None,
                                              source_session_index=source_index))
                for snapshot in detail["zone_snapshots"]:
                    base["zone_snapshots"].append(dict(snapshot, source_session_index=source_index))
                for duration in detail["zone_durations"]:
                    base["zone_durations"].append(dict(duration, source_session_index=source_index))
            base["samples"].extend(boundary_observations)
            base["samples"].sort(key=lambda sample: sample["elapsed_seconds"])
            for component in ("samples", "laps"):
                if base[component]:
                    base["components"][component] = _component(base[component], units=SAMPLE_UNITS if component == "samples" else LAP_UNITS, complete=False)
                    base["components"][component]["availability"] = "partial"
            if base["zone_snapshots"] or base["zone_durations"]:
                base["components"]["zones"] = _component(base["zone_snapshots"] + base["zone_durations"], complete=False)
                base["components"]["zones"]["availability"] = "partial"
        complete = (not overlap and contiguous and not ambiguous_times and projected_sessions == len(sessions)
                    and all(session.get("sport") in {"running", "cycling", "swimming", "transition"} for session in sessions))
        base["metadata"]["session_structure"] = "multisession_complete" if complete else "multisession_partial"
        base["metadata"]["coverage"]["parent_cumulative_sample_distance"] = "unknown"
        global_activity = [value for name, value in messages if name == "activity"]
        if len(global_activity) == 1:
            base["metadata"]["coverage"]["recorded_global_timer_seconds"] = numeric(global_activity[0].get("total_timer_time"))
            base["metadata"]["coverage"]["recorded_global_timer_scope"] = "activity"
            if global_activity[0].get("num_sessions") not in (None, len(sessions)):
                complete = False
        if complete:
            relationships[0]["availability"] = "available"
            relationships[0]["duration_seconds"] = relationships[-1]["end_elapsed_seconds"]
            base["metadata"]["coverage"]["parent_duration_basis"] = "derived_contiguous_recorded_session_intervals"
            totals = [relation["distance_m"] for relation in relationships[1:]]
            if all(value is not None for value in totals):
                relationships[0]["distance_m"] = sum(totals)
                base["metadata"]["coverage"]["parent_distance_basis"] = "derived_complete_recorded_session_totals"
            if base["samples"]:
                base["components"]["samples"]["availability"] = "partial" if any(sample["gap"] for sample in base["samples"]) else "available"
        else:
            base["metadata"]["coverage"]["beta_blocker"] = "ambiguous_or_incomplete_multisession_structure"
            base["metadata"]["session_structure"] = "multisession_partial"
        return normalize_detail(base)
    projected = project_messages(messages)
    records = [value for name, value in messages if name == "record" and isinstance(value.get("timestamp"), datetime)]
    if len(records) > MAX_RECORDS:
        raise ValueError("FIT record limit exceeded")
    origin = sessions[0]["start_time"]
    counts = {}
    channels = {"heart_rate": "heart_rate_bpm", "speed": "speed_mps", "altitude": "elevation_m", "cadence": "cadence_rpm", "power": "power_w"}
    for record in records:
        index = int((record["timestamp"] - origin).total_seconds() // 30)
        values = counts.setdefault(index, {})
        for field, name in channels.items():
            value = numeric(record.get("enhanced_" + field, record.get(field)))
            if value is not None and (name == "elevation_m" or value >= 0):
                values.setdefault(name, []).append(value)
    for index, row in enumerate(projected["rows"]):
        values = counts.get(index, {})
        sample = {"elapsed_seconds": row["time"], "distance_m": row.get("distance"),
                  "heart_rate_bpm": row.get("heartrate"), "speed_mps": row.get("velocity_smooth"),
                  "elevation_m": row.get("altitude"),
                  "cadence_rpm": sum(values["cadence_rpm"]) / len(values["cadence_rpm"]) if values.get("cadence_rpm") else None,
                  "power_w": sum(values["power_w"]) / len(values["power_w"]) if values.get("power_w") else None,
                  "channel_counts": {name: len(values.get(name, [])) for name in channels.values()},
                  "timer_running_fraction": row.get("timer_running_fraction"), "timer_state": row.get("timer_state"),
                  "moving_state": "unknown", "moving_fraction": None, "gap": not bool(values)}
        base["samples"].append(sample)
    for index, row in enumerate(projected["laps"]):
        base["laps"].append({"ordinal": index, "source_index": row["lap_index"],
                             "start_elapsed_seconds": row.get("start_time_s"), "start_distance_m": row.get("start_distance_m"),
                             "distance_m": row.get("distance_m"), "duration_seconds": row.get("elapsed_time_s"),
                             "timer_duration_seconds": row.get("timer_duration_s"), "moving_duration_seconds": row.get("moving_time_s"),
                             "heart_rate_bpm": row.get("avg_heartrate"), "elevation_gain_m": row.get("elevation_gain_m"),
                             "elevation_loss_m": row.get("elevation_loss_m")})
    zones = projected["activity_hr_zones"]
    if zones["boundaries"]:
        base["zone_snapshots"].append({"scope": "activity_recorded", "source": "garmin_personal", "unit": "bpm",
                                       "method": zones["basis"], "boundaries": [dict(bound, min_bpm=bound.get("min_bpm")) for bound in zones["boundaries"]]})
    if zones["source_index_times_s"]:
        base["zone_durations"].append({"scope": "provider_recorded", "source": "garmin_personal", "unit": "seconds",
                                       "values": {"source_index_" + str(index): value for index, value in enumerate(zones["source_index_times_s"])},
                                       "method": "fit_array_index_unmapped", "missing_reason": "zone_index_mapping_unknown"})
    for component, units in (("samples", SAMPLE_UNITS), ("laps", LAP_UNITS)):
        base["components"][component] = _component(base[component], units=units)
    base["components"]["split_groups"] = _component([], supported=False, complete=False)
    base["components"]["zones"] = _component(base["zone_snapshots"] + base["zone_durations"])
    for name in channels.values():
        known = sum(sample.get(name) is not None for sample in base["samples"])
        base["components"]["samples"]["field_coverage"][name] = {"availability": "available" if known == len(base["samples"]) else "partial" if known else "not_recorded",
                                                                "known_count": known, "missing_count": len(base["samples"]) - known}
    base["metadata"].update({"activity_start_utc": projected["metadata"]["activity_start_utc"], "session_structure": "single_session"})
    if any(sample["gap"] for sample in base["samples"]):
        base["components"]["samples"]["availability"] = "partial"
    return normalize_detail(base)
