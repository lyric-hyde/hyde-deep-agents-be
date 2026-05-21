from __future__ import annotations

from collections import defaultdict
from typing import Any, DefaultDict, Dict, List, Optional

from hyde_deep_agent.api_models import (
    AgentResource,
    ControlPlaneResource,
    DataSourceResource,
    PatchResource,
    RunEvent,
    RunResource,
    RuntimeInstance,
    SessionResource,
    SkillResource,
)
from hyde_deep_agent.defaults import default_control_plane


class MemoryStore:
    """Small in-process store for the PoC API; durable copies also go to RDS/S3."""

    def __init__(self) -> None:
        default = default_control_plane()
        self.control_planes: Dict[str, ControlPlaneResource] = {default.metadata.id: default}
        self.agents: Dict[str, AgentResource] = {}
        self.skills: Dict[str, SkillResource] = {}
        self.data_sources: Dict[str, DataSourceResource] = {}
        self.runtimes: Dict[str, RuntimeInstance] = {}
        self.sessions: Dict[str, SessionResource] = {}
        self.runs: Dict[str, RunResource] = {}
        self.patches: Dict[str, PatchResource] = {}
        self.events: DefaultDict[str, List[RunEvent]] = defaultdict(list)
        self.approvals: Dict[str, Dict[str, Any]] = {}
        self.questions: Dict[str, Dict[str, Any]] = {}

    def get_control_plane(self, control_plane_id: str = "default") -> ControlPlaneResource:
        if control_plane_id not in self.control_planes:
            raise KeyError("unknown control plane: %s" % control_plane_id)
        return self.control_planes[control_plane_id]

    def put_control_plane(self, resource: ControlPlaneResource) -> ControlPlaneResource:
        resource.metadata.version += 1
        self.control_planes[resource.metadata.id] = resource
        return resource

    def list_events(self, run_id: str, after: Optional[int] = None) -> List[RunEvent]:
        rows = self.events.get(run_id, [])
        if after is None:
            return rows
        return [row for row in rows if row.sequence > after]

    def append_event(self, event: RunEvent) -> RunEvent:
        event.sequence = len(self.events[event.run_id]) + 1
        self.events[event.run_id].append(event)
        return event


store = MemoryStore()
