"""CRLF line endings throughout (the graph must cut and address it byte-exactly)."""


class Window:
    size = 3

    def push(self, item: int) -> None:
        self.items = [*getattr(self, 'items', []), item][-self.size :]

    def total(self) -> int:
        return sum(getattr(self, 'items', []))


def make_window() -> Window:
    return Window()
