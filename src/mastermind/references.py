"""Compatibility import for Weaver references."""
import sys

from mastermind_weaver import references as _implementation

sys.modules[__name__] = _implementation
