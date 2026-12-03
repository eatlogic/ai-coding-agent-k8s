class AgentError(Exception):
    """An actionable workflow failure."""


class AdvisoryError(AgentError):
    """Fail closed when trusted advisory evidence is unavailable or inconsistent."""
