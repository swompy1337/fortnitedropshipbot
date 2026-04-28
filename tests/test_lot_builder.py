from fdsbot.config import Templates
from fdsbot.funpay.lot_builder import build_lot
from fdsbot.lolz.client import LolzItem


def _make_item(**overrides) -> LolzItem:
    base = dict(
        item_id=1,
        url="https://lzt.market/1/",
        title="t",
        description="",
        price=1000,
        currency="RUB",
        seller="seller",
        skins=120,
        pickaxes=40,
        emotes=30,
        gliders=20,
        level=80,
        vbucks=1500,
        region="EU",
        skin_names=["Renegade Raider", "Black Knight", "Floss", "Wingman"],
    )
    base.update(overrides)
    return LolzItem(**base)


def test_rare_line_truncates_with_idr():
    item = _make_item(skin_names=["Renegade Raider", "Black Knight", "Galaxy"])
    built = build_lot(item, Templates())
    assert "И ДР" in built.title
    # Top tier appears first
    assert built.title.index("Renegade Raider") < built.title.index("И ДР")


def test_no_rare_drops_separator():
    item = _make_item(skin_names=["Recruit"])
    built = build_lot(item, Templates(title="Fortnite | {RARE_LINE} | {SKINS} скинов"))
    assert "| |" not in built.title
    assert "120 скинов" in built.title


def test_description_lists_all_rares():
    item = _make_item(skin_names=["Renegade Raider", "Black Knight"])
    built = build_lot(item, Templates())
    assert "Renegade Raider" in built.description
    assert "Black Knight" in built.description


def test_title_truncated():
    item = _make_item(skin_names=["Aerial Assault Trooper", "Renegade Raider", "Ghoul Trooper"])
    built = build_lot(
        item,
        Templates(title="Fortnite | {RARE_LINE} | {SKINS} скинов | {EMAIL_STATUS}"),
    )
    assert len(built.title) <= 55
