import pytest

from fdsbot.lolz.client import _names_from, parse_item_id


def test_parse_url():
    assert parse_item_id("https://lzt.market/1234567/") == 1234567
    assert parse_item_id("https://lolz.live/market/9876543/some-slug") == 9876543


def test_parse_int_string():
    assert parse_item_id("42") == 42


def test_parse_invalid():
    with pytest.raises(ValueError):
        parse_item_id("not-a-url")


def test_names_from_string():
    assert _names_from({"fortniteSkins": "Renegade Raider, Black Knight"}, "fortniteSkins") == [
        "Renegade Raider",
        "Black Knight",
    ]


def test_names_from_list_of_dicts():
    payload = {"fortniteSkins": [{"name": "Galaxy"}, {"title": "Sparkle"}]}
    assert _names_from(payload, "fortniteSkins") == ["Galaxy", "Sparkle"]


def test_names_from_fallback_keys():
    payload = {"fortniteEmotes": ["Floss", "Take The L"]}
    assert _names_from(payload, "fortniteDance", "fortniteEmotes") == ["Floss", "Take The L"]
