"""Explicit account-bound source adapter; no environment or legacy DB access."""
from __future__ import annotations

import hashlib
import json
import math
import hmac
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

MAX_JSON_BYTES = 4 * 1024 * 1024


class SourcePayloadError(RuntimeError):
    pass


@dataclass(frozen=True)
class SourceDetailBundle:
    archive: bytes
    source_identity: dict
    summary_payload: dict
    split_groups: list = field(default_factory=list)
    zone_durations: list = field(default_factory=list)
    current_zone_snapshots: list = field(default_factory=list)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


class MeteredResponse:
    """Count all response bytes including token/metadata JSON and archive chunks."""
    def __init__(self, response, meter, key):
        self.response, self.meter, self.key = response, meter, key
        self.count, self._body, self.finished = 0, None, False

    def __getattr__(self, name):
        return getattr(self.response, name)

    def iter_content(self, chunk_size=65536, **kwargs):
        try:
            # Budget counts decoded response body bytes, not TCP/TLS overhead.
            # requests respects this chunk ceiling; reject nonconforming fakes.
            for chunk in self.response.iter_content(chunk_size=min(chunk_size, 65536), **kwargs):
                self.count += len(chunk)
                self.meter.record(self.key, bytes_received=self.count)
                if len(chunk) > 65536:
                    raise SourcePayloadError("Source transport exceeded bounded chunk size")
                yield chunk
            self.meter.record(self.key, bytes_received=self.count, complete=True)
            self.finished = True
        finally:
            if not self.finished:
                self.close()

    def close(self):
        self.response.close()
        if not self.finished:
            self.finished = True
            self.meter.record(self.key, bytes_received=self.count, aborted=True)

    @property
    def content(self):
        if self._body is None:
            chunks, size = [], 0
            try:
                for chunk in self.iter_content():
                    size += len(chunk)
                    if size > MAX_JSON_BYTES:
                        raise SourcePayloadError("Source JSON size limit exceeded")
                    chunks.append(chunk)
                self._body = b"".join(chunks)
            finally:
                self.close()
        return self._body

    def json(self, **kwargs):
        try:
            return json.loads(self.content, parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite JSON")))
        except (ValueError, UnicodeError) as error:
            raise SourcePayloadError("Invalid bounded source JSON") from error

    @property
    def text(self):
        # Garmin's token exchange consumes raw JWT text rather than JSON.
        return self.content.decode("utf-8", errors="strict")


class MeteredSession:
    """Injected requests-compatible session; reserve every HTTP request durably."""
    def __init__(self, transport, meter, *, clock):
        self.transport, self.meter, self.clock = transport, meter, clock

    def request(self, method, url, **kwargs):
        key = uuid.uuid4().hex
        receipt = self.meter.reserve(key)
        if receipt.get("replayed"):
            raise SourcePayloadError("Replayed reservation cannot authorize another HTTP dispatch")
        # Even ordinary JSON is streamed so response size is bounded before load.
        kwargs["stream"] = True
        try:
            response = self.transport.request(method, url, **kwargs)
        except BaseException:
            self.meter.record(key, aborted=True)
            raise
        status = response.status_code
        retry_at = None
        if status == 429:
            raw = response.headers.get("Retry-After")
            try:
                seconds = float(raw)
                retry_at = self.clock() + max(0, seconds) if math.isfinite(seconds) else self.clock() + 60
            except (ValueError, TypeError):
                try:
                    retry_at = parsedate_to_datetime(raw).timestamp()
                except (ValueError, TypeError, OverflowError):
                    retry_at = self.clock() + 60
        wrapped = MeteredResponse(response, self.meter, key)
        try:
            self.meter.record(key, status=status, retry_after=retry_at,
                              auth_failed=method.upper() == "POST" and status in (400, 401))
        except BaseException:
            wrapped.close()
            raise
        if status != 200:
            # Existing client consumes only headers/status for error handling.
            # Abort unread bodies now, including non-binary JSON error calls.
            wrapped.close()
        return wrapped

    def close(self):
        return self.transport.close()


class GarminSourceAdapter:
    """Wrap an explicitly injected GarminPersonalClient and verified account.

    Credential custody stays with that client; this adapter neither opens an env
    file nor stores a token or arbitrary provider payload in canonical evidence.
    """
    provider = "garmin"
    source = "garmin_personal"

    def __init__(self, client, account_scope, *, binding, meter=None, clock=None):
        if not isinstance(account_scope, str) or not account_scope or account_scope == "legacy-unbound":
            raise ValueError("Explicit verified source account binding required")
        self.client, self.account_scope = client, account_scope
        self.binding = dict(binding) if isinstance(binding, dict) else {}
        self._verify_binding()
        if meter is not None:
            if isinstance(client.session, MeteredSession):
                client.session.meter = meter
            else:
                client.session = MeteredSession(client.session, meter, clock=clock or client.clock)

    def _verify_binding(self):
        # Host supplies a persisted confirmed binding; never discover it through
        # legacy global paths or silently accept key/region/account rotation.
        fingerprint = self.binding.get("source_identity")
        if (self.binding.get("account_scope") != self.account_scope
                or self.binding.get("base_url") != self.client.base_url
                or not isinstance(fingerprint, str)
                or not hmac.compare_digest(fingerprint, self.client.fingerprint)):
            raise SourcePayloadError("Source account/key/region binding requires explicit reconciliation")

    def identity(self, identifier):
        return {"provider": self.provider, "account_scope": self.account_scope,
                "source_activity_id": str(identifier), "source": self.source,
                "metrics_source": self.source, "stream_source": self.source}

    @staticmethod
    def _garmin_id(identifier):
        if not isinstance(identifier, str) or not identifier.isascii() or not identifier.isdigit() or str(int(identifier)) != identifier or int(identifier) <= 0:
            raise SourcePayloadError("Unsupported Garmin identifier representation")
        return int(identifier)

    def discover(self, start_date, end_date, cursor=0, *, limit=50):
        self._verify_binding()
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid bounded discovery page")
        records = self.client.activities(start_date, end_date, start=cursor, limit=limit)
        if not isinstance(records, list) or len(records) > limit:
            raise SourcePayloadError("Invalid discovery page shape")
        items = [self.summary(row) for row in records]
        return {"items": items, "next_cursor": cursor + len(items) if len(items) == limit else None,
                "relationships_complete": False,
                "limitations": ["Provider search excludes child summaries; archive session evidence is inspected separately"]}

    def summary(self, row):
        if not isinstance(row, dict) or type(row.get("activityId")) is not int or row["activityId"] <= 0:
            raise SourcePayloadError("Summary missing a valid source identity")
        identifier = str(row["activityId"])
        kind = row.get("activityType", {})
        kind = kind.get("typeKey") if isinstance(kind, dict) else None
        from sports import activity_sport, activity_sub_sport
        sport = activity_sport(kind)
        if sport == "multisport":
            sport = "triathlon"
        invalid = []
        def measure(source):
            value = row.get(source)
            result = _number(value)
            if value is not None and (result is None or result < 0):
                invalid.append(source)
                return None
            return result
        payload = {"source": self.source, "source_activity_id": identifier, "provider": self.provider,
                   "account_scope": self.account_scope, "sport": sport, "source_type": kind[:128] if isinstance(kind, str) else None,
                   "sub_sport": activity_sub_sport(kind),
                   "start_time": row.get("startTimeGMT"), "start_date": row.get("startTimeLocal"),
                   "distance_m": measure("distance"), "elevation_gain_m": measure("elevationGain"),
                   "elapsed_duration_seconds": measure("elapsedDuration"), "timer_duration_seconds": measure("duration"),
                   "moving_duration_seconds": measure("movingDuration"),
                   "avg_heart_rate_bpm": measure("averageHR"), "max_heart_rate_bpm": measure("maxHR"),
                   "avg_power_w": measure("averagePower"), "normalized_power_w": measure("normalizedPower"),
                   "training_load": measure("activityTrainingLoad"),
                   "coverage": {"summary": "available", "detail": "not_attempted", "duration_basis": "elapsed"}}
        payload["duration_seconds"] = payload["elapsed_duration_seconds"]
        if invalid:
            payload["coverage"]["invalid_fields"] = ",".join(invalid)
        # Hash the sanitized source observation, never a location-bearing payload.
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return {"source_activity_id": identifier, "payload": payload, "source_payload_hash": digest}

    def fetch_detail(self, identifier):
        self._verify_binding()
        value = self._garmin_id(identifier)
        metadata = self.client.activity(value)
        if not isinstance(metadata, dict) or type(metadata.get("activityId")) is not int or str(metadata["activityId"]) != identifier:
            raise SourcePayloadError("Source detail identity mismatch")
        archive = self.client.download_activity(value)
        if not isinstance(archive, bytes):
            raise SourcePayloadError("Source archive is not bytes")
        summary_source = dict(metadata)
        if isinstance(metadata.get("summaryDTO"), dict):
            summary_source.update(metadata["summaryDTO"])
        summary_source["activityId"] = value
        summary_source["activityType"] = metadata.get("activityTypeDTO", metadata.get("activityType", {}))
        summary = self.summary(summary_source)["payload"]
        splits = []
        for index, group in enumerate(metadata.get("splitSummaries") or []):
            if index >= 1000 or not isinstance(group, dict):
                raise SourcePayloadError("Invalid bounded split groups")
            item = {"ordinal": index, "source_index": index,
                    "split_type": str(group.get("splitType", "unknown"))[:64]}
            for source, target in (("noOfSplits", "split_count"), ("distance", "distance_m"), ("duration", "duration_seconds"),
                                   ("averageHR", "heart_rate_bpm"), ("maxHR", "max_heart_rate_bpm"),
                                   ("elevationGain", "elevation_gain_m"), ("elevationLoss", "elevation_loss_m")):
                measurement = _number(group.get(source))
                item[target] = measurement if measurement is not None and measurement >= 0 else None
                if target == "split_count" and item[target] is not None:
                    if item[target] != int(item[target]):
                        raise SourcePayloadError("Noninteger split group count")
                    item[target] = int(item[target])
            splits.append(item)
        seconds = {str(index): _number(summary_source.get("hrTimeInZone_" + str(index))) for index in range(1, 6)}
        seconds = {key: number if number is None or number >= 0 else None for key, number in seconds.items()}
        zone_durations = []
        if any(number is not None for number in seconds.values()):
            zone_durations.append({"scope": "provider_recorded", "source": self.source, "unit": "seconds", "values": seconds,
                                   "method": "garmin_reported_zone_seconds_no_historical_bounds", "missing_reason": "historical_bounds_not_established_by_provider_seconds"})
        return SourceDetailBundle(archive, self.identity(identifier), summary, splits, zone_durations)
