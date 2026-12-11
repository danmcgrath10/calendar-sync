from calsync import tagging as t


def test_copy_id_deterministic_and_valid():
    a = t.copy_event_id("inst", 1, "abc", 2)
    assert a == t.copy_event_id("inst", 1, "abc", 2)
    assert a != t.copy_event_id("inst", 1, "abc", 3)
    assert a.startswith("cs00") and len(a) == 36
    assert set(a) <= set("0123456789abcdefghijklmnopqrstuv")
    assert t.looks_like_copy_id(a)
    assert t.looks_like_copy_id(a + "_20261215T170000Z")


def test_random_google_ids_not_copies():
    assert not t.looks_like_copy_id("7k2n9q0abcdefghijklmn12345")
    assert not t.looks_like_copy_id(None)


def test_is_managed_any_owner_or_id_shape():
    assert t.is_managed({"id": "x", "extendedProperties": {"private": {"calsync": "1", "calsync_owner": "other"}}})
    assert t.is_managed({"id": t.copy_event_id("i", 1, "e", 2)})
    assert t.is_managed({"id": "x_1", "recurringEventId": t.copy_event_id("i", 1, "e", 2)})
    assert not t.is_managed({"id": "plain"})


def test_is_ours_only_for_owner():
    e = {"extendedProperties": {"private": t.tags("inst", 1, "e")}}
    assert t.is_ours(e, "inst") and not t.is_ours(e, "other")


def test_instance_suffix():
    assert t.instance_suffix({"dateTime": "2026-12-15T09:00:00-08:00"}) == "20261215T170000Z"
    assert t.instance_suffix({"date": "2026-12-15"}) == "20261215"
