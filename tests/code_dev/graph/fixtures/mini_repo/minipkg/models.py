"""A class hierarchy: diamond MRO through in-repo bases, super(), a property setter (#2)."""

from collections import OrderedDict


class Base:
    def __init__(self, name: str) -> None:
        self.name = name

    def describe(self) -> str:
        return f"base:{self.name}"


class Mixin:
    def describe(self) -> str:
        return "mixin+" + super().describe()


class Derived(Mixin, Base):
    """MRO: Derived, Mixin, Base, object."""

    def __init__(self, name: str, value: int = 0) -> None:
        super().__init__(name)
        self._value = value

    @property
    def value(self) -> int:
        return self._value

    @value.setter
    def value(self, new: int) -> None:
        self._value = new

    @staticmethod
    def make(name: str) -> "Derived":
        return Derived(name)

    class Meta:
        ordering = ("name",)

        def label(self) -> str:
            return "meta"


class Leaf(Derived):
    def describe(self) -> str:
        return "leaf+" + super().describe()


class Registry(OrderedDict):
    """External base class (stdlib)."""

    def register(self, key: str, value: object) -> None:
        self[key] = value
