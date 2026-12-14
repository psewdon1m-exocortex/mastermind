"""Compatibility import for Weaver search content."""
import sys

from mastermind_weaver import search_content as _implementation

sys.modules[__name__] = _implementation
