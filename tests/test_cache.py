import pytest

from adsaudit.cache import DiskCache, cache_key


def test_key_is_stable_regardless_of_dict_order():
    assert cache_key("jev", {"a": 1, "b": 2}) == cache_key("jev", {"b": 2, "a": 1})


def test_key_changes_with_any_part():
    assert cache_key("jev", "m1", "state") != cache_key("jev", "m2", "state")


def test_round_trip(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    assert cache.get(key) is None
    cache.put(key, {"answer": 0.9})
    assert cache.get(key) == {"answer": 0.9}


def test_corrupt_entry_reads_as_miss(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    cache.put(key, {"ok": True})
    (tmp_path / "jev" / f"{key}.json").write_text("{not json")
    assert cache.get(key) is None


def test_non_json_parts_fail_loudly():
    with pytest.raises(ValueError, match="plain JSON"):
        cache_key("jev", object())
