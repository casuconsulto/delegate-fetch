"""the kind registry: a dispatch table, and the scope boundary.

adapters register by kind; core dispatches through this table and
never switches on kind names. unknown kind fails loud — there is
no arbitrary-url kind, and adding a kind is widening scope, which
is an install decision made by whoever installs the service.
"""

from __future__ import annotations

from ..errors import permanent
from .article import ArticleText
from .base import Adapter, Artifact, Context, Result
from .media import Media
from .youtube import YouTubeTranscript

__all__ = ["Adapter", "Artifact", "Context", "Result", "Registry",
           "default_registry", "ArticleText", "Media",
           "YouTubeTranscript"]


class Registry:
    def __init__(self):
        self._table = {}

    def register(self, adapter: Adapter) -> Adapter:
        if adapter.kind in self._table:
            raise ValueError(f"kind already registered: {adapter.kind}")
        self._table[adapter.kind] = adapter
        return adapter

    def get(self, kind: str) -> Adapter:
        try:
            return self._table[kind]
        except KeyError:
            raise permanent(
                f"unknown kind: {kind} (registered: "
                f"{', '.join(sorted(self._table))})")

    def kinds(self):
        return sorted(self._table)

    def capabilities(self):
        return [self._table[k].capability() for k in self.kinds()]


def default_registry() -> Registry:
    registry = Registry()
    registry.register(YouTubeTranscript())
    registry.register(ArticleText())
    registry.register(Media())
    return registry
