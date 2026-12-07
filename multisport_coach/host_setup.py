"""One bounded human-only setup fact save; no arbitrary batch or model authority."""
from .domain import API_VERSION, Principal, fields, require, text, vector
from .projections import enqueue_canonical_export


def save_setup(service, principal, envelope):
    require(isinstance(principal, Principal) and principal.installation_id == service.database.installation_id and principal.role == "human", "Authenticated human setup required")
    fields(envelope, {"api_version", "request_id", "expected_revisions", "payload"}, {"api_version", "request_id", "expected_revisions", "payload"})
    require(envelope["api_version"] == API_VERSION, "Unsupported setup version")
    text(envelope["request_id"], "request ID", 128)
    expected = vector(envelope["expected_revisions"])
    fields(envelope["payload"], {"changes"}, {"changes"})
    changes = envelope["payload"]["changes"]
    require(isinstance(changes, list) and 2 <= len(changes) <= 20, "Setup changes exceed bounded scope")
    require(all(isinstance(item, dict) and item.get("kind") in {"profile", "availability", "event", "goal"} for item in changes), "Setup can edit only athlete profile, availability, event and goal facts")
    require(sum(item["kind"] == "profile" for item in changes) == 1 and sum(item["kind"] == "availability" for item in changes) == 1, "Setup requires exactly one profile and availability")
    require(len({(item["kind"],item["id"]) for item in changes}) == len(changes), "Duplicate setup changes")
    ordered = sorted(changes, key=lambda item: {"profile":0,"availability":1,"event":2,"goal":3}[item["kind"]])
    with service.database.transaction(service.lease) as tx:
        def action():
            service._check(tx, principal, expected)
            records = [service._put(tx, principal, item, expected) for item in ordered]
            profiles = tx.list("profile", principal.athlete_id, limit=1)
            availability = tx.list("availability", principal.athlete_id, limit=1)
            require(profiles[0]["payload"]["timezone"] == availability[0]["payload"]["timezone"], "Setup timezones must match")
            enqueue_canonical_export(tx, principal.athlete_id)
            return service._bounded({"ok": True, "status": "updated", "value": records, "revisions": service._result_vector(tx, principal, records), "as_of": service.clock(), "warnings": service._schedule_warnings(tx, principal)})
        scope = f"{principal.installation_id}:{principal.athlete_id}:{principal.actor_id}:setup"
        return tx.command(scope, envelope["request_id"], envelope, action)
