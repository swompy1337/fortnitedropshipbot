from fdsbot.services.pricing import apply_markup


def test_basic_markup():
    assert apply_markup(1000, 1.20) == 1200


def test_rounds_to_tens_for_large_amounts():
    # 1234 * 1.2 = 1480.8 → 1480
    assert apply_markup(1234, 1.2) == 1480


def test_rounds_to_int_for_small_amounts():
    assert apply_markup(50, 1.5) == 75


def test_invalid_markup():
    import pytest
    with pytest.raises(ValueError):
        apply_markup(100, 0)
