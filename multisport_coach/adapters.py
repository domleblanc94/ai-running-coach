"""In-process contract fixtures, not production HA/MCP transport integrations.

Hosts authenticate the Principal outside the request and inject one service;
there is no path rebinding, scheduler, provider dispatch or host business logic.
"""
from dataclasses import replace


class StandaloneAdapter:
    def __init__(self, service, principal):
        self.service, self.principal = service, principal

    def command(self, operation, envelope):
        return self.service.execute(operation, envelope, self.principal)

    def query(self, operation, **parameters):
        return self.service.query(operation, self.principal, **parameters)

    def confirm_outcome(self, envelope):
        return self.command("confirm_outcome", envelope)

    def move_session(self, envelope):
        return self.command("move_session", envelope)

    def swap_sessions(self, envelope):
        return self.command("swap_sessions", envelope)

    def session_review(self, session_id, **selection):
        return self.query("session_review", session_id=session_id, **selection)

    def report_history(self, report_id, **selection):
        return self.query("report_history", report_id=report_id, **selection)

    def training_comparison(self, spec):
        return self.query("training_comparison", spec=spec)

    def save_chart(self, envelope):
        return self.command("save_chart", envelope)

    def evaluate_chart(self, chart_id):
        return self.query("evaluate_chart", chart_id=chart_id)

    def upload_course(self, data):
        return self.service.upload_course(self.principal, data)

    def import_course(self, envelope):
        return self.command("import_course", envelope)

    def request_elevation(self, envelope):
        return self.command("request_elevation", envelope)

    def race_workspace(self, event_id):
        return self.query("race_workspace", event_id=event_id)

    def course_profile(self, course_version_id, **selection):
        return self.query("course_profile", course_version_id=course_version_id, **selection)

    def export_course(self, course_version_id, **selection):
        return self.service.export_course(self.principal, course_version_id, **selection)

    def request_review(self, envelope):
        return self.command("request_review", envelope)

    def coaching_readiness(self):
        return self.query("coaching_readiness")

    def coaching_health(self):
        return self.query("coaching_health")

    def coaching_job(self, job_id):
        return self.query("coaching_job", job_id=job_id)

    def activity_details(self, identity, *, components=None):
        return self.query("activity_details", identity=identity, components=components)

    def get_ingest_job(self, job_id):
        return self.query("get_ingest_job", job_id=job_id)

    def ingest_status(self, account_scope):
        return self.query("ingest_status", account_scope=account_scope)



class HomeAssistantAdapter(StandaloneAdapter):
    """Local authenticated human HA contract adapter."""


class MCPAdapter(StandaloneAdapter):
    def __init__(self, service, principal):
        super().__init__(service, replace(principal, role="mcp", autonomous_apply=False))
