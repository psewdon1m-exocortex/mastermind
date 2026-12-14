"""Mastermind adapter for the independently released Weaver library."""
import sys
from importlib import import_module

from mastermind_weaver import ConsumerProfile, ExecutePlacement, Lookup, Placement, Scope, Similar, Walk
from mastermind_weaver import Weaver as WeaverEngine

from ..semantic import Semantic

# Preserve the original module identities for existing internal consumers.
for name in ("bibliotekar", "evidence", "execution", "graph", "identity", "index", "knowledge",
             "objects", "pipeline", "planning", "policy", "profiles", "related", "requests", "settings", "template"):
    implementation = import_module("mastermind_weaver." + name)
    sys.modules[__name__ + "." + name] = implementation
    globals()[name] = implementation


class Weaver(WeaverEngine):
    def __init__(self, service, *, worker=None, semantic=None, calibration=None, profiles=()):
        semantic_provider = semantic or getattr(service, "semantic", None) or Semantic(service, worker=worker)
        super().__init__(service, semantic=semantic_provider, worker=worker, calibration=calibration, profiles=profiles)


__all__ = ["ConsumerProfile", "ExecutePlacement", "Lookup", "Placement", "Scope", "Similar", "Walk", "Weaver"]
