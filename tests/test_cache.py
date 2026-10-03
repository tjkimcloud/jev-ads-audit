import json
import os
import threading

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
    (tmp_path / "jev" / key[:2] / f"{key}.json").write_text("{not json")
    assert cache.get(key) is None


def test_non_json_parts_fail_loudly():
    with pytest.raises(ValueError, match="plain JSON"):
        cache_key("jev", object())


def test_nan_fails_loudly():
    with pytest.raises(ValueError, match="plain JSON"):
        cache_key("jev", float("nan"))


def test_entries_are_sharded_by_key_prefix(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    cache.put(key, [1])
    assert (tmp_path / "jev" / key[:2] / f"{key}.json").exists()


def test_concurrent_puts_of_one_key_stay_valid(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    errors = []

    def writer(n):
        try:
            for i in range(200):
                cache.put(key, {"writer": n, "i": i, "pad": "x" * 2000})
        except Exception as exc:  # noqa: BLE001 - collect anything a thread hits
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    final = json.loads((tmp_path / "jev" / key[:2] / f"{key}.json").read_text())
    assert final["i"] == 199
    assert cache.get(key) == final
    assert not list(tmp_path.rglob("*.tmp"))


def test_failed_write_leaves_no_temp_file(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        cache.put(key, {"ok": True})
    assert not list(tmp_path.rglob("*.tmp"))
    assert cache.get(key) is None


def test_deep_nesting_is_a_value_error(monkeypatch):
    # json.dumps's depth limit varies by Python version, so make it raise directly.
    def too_deep(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(json, "dumps", too_deep)
    with pytest.raises(ValueError, match="plain JSON"):
        cache_key("jev", [[["deep"]]])


def test_too_deep_entry_reads_as_miss(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    cache.put(key, [1])

    def too_deep(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(json, "loads", too_deep)
    assert cache.get(key) is None


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("1" * 5000, id="int-over-digit-limit"),
        pytest.param(b"\xff\xfe{", id="not-utf8"),
    ],
)
def test_undecodable_entry_reads_as_miss(tmp_path, content):
    cache = DiskCache(tmp_path, "jev")
    key = cache_key("x")
    cache.put(key, [1])
    path = tmp_path / "jev" / key[:2] / f"{key}.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    assert cache.get(key) is None
