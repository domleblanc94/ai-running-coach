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


class HomeAssistantAdapter(StandaloneAdapter):
    """Local authenticated human HA contract adapter."""


class MCPAdapter(StandaloneAdapter):
    def __init__(self, service, principal):
        super().__init__(service, replace(principal, role="mcp", autonomous_apply=False))
