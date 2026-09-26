"""Type-gate canary. Every marked line is deliberately ill-typed.

`make python-typecheck` passes only while ty still flags each line (unused-ignore-comment = error).
Mutations: (a) make a line well-typed, keep the comment -> red; (b) drop a comment -> red.
"""

from pydantic import BaseModel


def takes_int(x: int) -> int:
    return x


class Canary(BaseModel):
    x: int


takes_int("not an int")  # ty: ignore[invalid-argument-type]
Canary(x=object())  # ty: ignore[invalid-argument-type]
Canary()  # ty: ignore[missing-argument]
c = Canary(x=1)
c.x = "text"  # ty: ignore[invalid-assignment]
Canary(x=1, extra=2)  # ty: ignore[pydantic-discarded-extra-argument]
