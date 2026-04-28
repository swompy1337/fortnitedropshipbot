from fdsbot.tiers import detect_rare_items


def test_detects_top_tier():
    rares = detect_rare_items([
        "Renegade Raider",
        "Honor Guard",
        "Recruit",  # filler
    ])
    assert [t.name for t in rares][:2] == ["Renegade Raider", "Honor Guard"]


def test_priority_ordering():
    rares = detect_rare_items(["Black Knight", "Aerial Assault Trooper", "Floss"])
    # Aerial Assault Trooper (10) > Black Knight (8) > Floss (6)
    assert [t.name for t in rares] == ["Aerial Assault Trooper", "Black Knight", "Floss"]


def test_case_insensitive():
    rares = detect_rare_items(["GHOUL TROOPER", "ghoul trooper"])
    assert len(rares) == 1
    assert rares[0].name == "Ghoul Trooper"


def test_no_match():
    assert detect_rare_items(["Recruit", "Wingman"]) == []
