from dataclasses import dataclass
from typing import Protocol

@dataclass(frozen=True)
class Window:
    i: int
    busy: float
    waits: tuple[int,...]
    latencies: tuple[int,...]
    observe_only: bool=False

@dataclass(frozen=True)
class Intent:
    source: str
    target: int
    reason: str

@dataclass(frozen=True)
class Receipt:
    request_id: str
    old: int
    actual: int
    changed: bool

class Skill(Protocol):
    name: str
    def decide(self, window: Window) -> Intent | None: ...
    def feedback(self, receipt: Receipt) -> None: ...
    def reset(self) -> None: ...

class WeightPort(Protocol):
    def read(self) -> int: ...
    def write(self, value: int, reason: str) -> None: ...
