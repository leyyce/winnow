# app/registry — top-level registry domain
# Public surface: registry singleton + EntityConfig + ProjectRegistryEntry + ProjectBuilder ABC
from app.registry.manager import EntityConfig, ProjectRegistryEntry, registry
from app.registry.base import ProjectBuilder

__all__ = ["EntityConfig", "ProjectRegistryEntry", "ProjectBuilder", "registry"]
