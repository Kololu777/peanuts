import itertools
import random

import pytest

from canban.backend.rank import ALPHABET, between, is_valid_rank_key, rebalance_rank_keys


def assert_between(lo: str | None, hi: str | None) -> str:
    key = between(lo, hi)
    assert is_valid_rank_key(key)
    assert lo is None or lo < key
    assert hi is None or key < hi
    return key


def test_contract_examples() -> None:
    assert between(None, None) == "V"
    assert between(None, "1") == "0V"
    assert between("0V", "1") == "0k"
    assert between("V", "W") == "VV"


def test_all_pairs_in_small_domains() -> None:
    keys = set(ALPHABET[1:])
    for size in range(1, 5):
        keys.update("".join(digits) for digits in itertools.product("01Vz", repeat=size) if digits[-1] != "0")
    for key in keys:
        assert_between(None, key)
        assert_between(key, None)
    for lo, hi in itertools.combinations(sorted(keys), 2):
        assert_between(lo, hi)


def test_thousands_of_head_tail_and_tight_gap_insertions() -> None:
    head = tail = "V"
    lo, hi = "0zzzz", "1"
    for i in range(2500):
        head = assert_between(None, head)
        tail = assert_between(tail, None)
        key = assert_between(lo, hi)
        if i % 2:
            lo = key
        else:
            hi = key


def test_random_insertions_preserve_order() -> None:
    rng = random.Random(214)
    keys: list[str] = []
    for _ in range(5000):
        index = rng.randrange(len(keys) + 1)
        key = assert_between(keys[index - 1] if index else None, keys[index] if index < len(keys) else None)
        keys.insert(index, key)
    assert keys == sorted(set(keys))


@pytest.mark.parametrize("key", ["", "0", "V0", "a/b", "á", "😀"])
def test_invalid_keys(key: str) -> None:
    assert not is_valid_rank_key(key)
    with pytest.raises(ValueError):
        between(key, None)
    with pytest.raises(ValueError):
        between(None, key)


@pytest.mark.parametrize(("lo", "hi"), [("V", "V"), ("W", "V"), ("V1", "V")])
def test_bad_order(lo: str, hi: str) -> None:
    with pytest.raises(ValueError):
        between(lo, hi)


@pytest.mark.parametrize("count", [0, 1, 2, 61, 62, 63, 3844, 4000])
def test_rebalance(count: int) -> None:
    keys = rebalance_rank_keys(count)
    assert len(keys) == count
    assert keys == sorted(set(keys))
    assert all(is_valid_rank_key(k) for k in keys)
    if keys:
        width = max(map(len, keys))
        numeric = [sum(ALPHABET.index(d) * 62 ** (width - i - 1) for i, d in enumerate(k)) for k in keys]
        gaps = [b - a for a, b in itertools.pairwise([0, *numeric, 62**width])]
        assert max(gaps) - min(gaps) <= 1


def test_negative_rebalance() -> None:
    with pytest.raises(ValueError):
        rebalance_rank_keys(-1)
