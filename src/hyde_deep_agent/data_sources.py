from __future__ import annotations

from typing import List, Optional

from hyde_deep_agent.api_models import ControlPlaneResource, DataSourceSpec
from hyde_deep_agent.config import get_settings


def active_data_sources(control_plane: ControlPlaneResource, data_source_ids: Optional[List[str]] = None) -> List[DataSourceSpec]:
    ids = set(data_source_ids or [])
    sources = [source for source in control_plane.spec.data_sources if source.enabled]
    if ids:
        sources = [source for source in sources if source.name in ids]
        if not sources:
            raise ValueError("no enabled data sources match requested ids: %s" % ", ".join(sorted(ids)))
    if not sources:
        settings = get_settings()
        sources = [DataSourceSpec(name="default-local", root=settings.data_root)]
    return sources


def first_local_root(control_plane: ControlPlaneResource, data_source_ids: Optional[List[str]] = None) -> str:
    for source in active_data_sources(control_plane, data_source_ids):
        if source.type == "local":
            return source.root
    return get_settings().data_root
