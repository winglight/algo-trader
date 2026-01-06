from dataclasses import dataclass, field
from typing import List

@dataclass
class Test:
    a: int = 1
    b: List[int] = field(default_factory=list, init=False)
    c: int = field(default=2, init=False)

t = Test()
print(f"b exists: {hasattr(t, 'b')}")
if hasattr(t, 'b'):
    print(f"b value: {t.b}")

print(f"c exists: {hasattr(t, 'c')}")
if hasattr(t, 'c'):
    print(f"c value: {t.c}")
