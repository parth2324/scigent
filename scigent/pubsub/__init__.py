"""scigent.pubsub — typed in-process pub/sub registry (SOFT-1898, epic ps)."""

from scigent.pubsub.registry import PubSubRegistry, Topic

registry: PubSubRegistry = PubSubRegistry()

__all__ = ["PubSubRegistry", "Topic", "registry"]
