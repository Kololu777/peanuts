"""Fractional rank keys in SQLite BINARY collation order."""

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE = len(ALPHABET)
_DIGITS = {digit: i for i, digit in enumerate(ALPHABET)}


def is_valid_rank_key(key: str) -> bool:
    return bool(key) and key[-1] != "0" and all(digit in _DIGITS for digit in key)


def between(lo: str | None, hi: str | None) -> str:
    for bound in (lo, hi):
        if bound is not None and not is_valid_rank_key(bound):
            raise ValueError(f"Invalid rank key {bound!r}")
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError("Rank bounds must be strictly increasing")

    prefix: list[str] = []
    while True:
        i = len(prefix)
        lower = _DIGITS[lo[i]] if lo is not None and i < len(lo) else 0
        upper = _DIGITS[hi[i]] if hi is not None and i < len(hi) else BASE
        if upper - lower >= 2:
            prefix.append(ALPHABET[(lower + upper) // 2])
            return "".join(prefix)
        prefix.append(ALPHABET[lower])
        if upper - lower == 1:
            hi = None


def rebalance_rank_keys(count: int) -> list[str]:
    if count < 0:
        raise ValueError("count must be non-negative")
    width, capacity = 1, BASE
    while capacity <= count:
        width += 1
        capacity *= BASE
    keys = []
    for i in range(1, count + 1):
        value = i * capacity // (count + 1)
        digits = ["0"] * width
        for j in reversed(range(width)):
            value, digit = divmod(value, BASE)
            digits[j] = ALPHABET[digit]
        keys.append("".join(digits).rstrip("0"))
    return keys
