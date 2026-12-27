"""Whole-window sync helpers (pure logic, runs on any platform)."""

from moltskin.services.core.win32_sync import (
    char_for, key_lparam, pack_xy, scale_coord, wheel_wparam, window_score,
)


def test_scale_coord():
    assert scale_coord(500, 1000, 500) == 250
    assert scale_coord(10, 0, 500) == 10
    assert scale_coord(0, 1000, 500) == 0


def test_pack_xy_negative():
    assert pack_xy(3, 4) == (4 << 16) | 3
    assert pack_xy(-1, -2) == 0xFFFEFFFF


def test_wheel_wparam_signed_delta():
    assert wheel_wparam(120, 0) == 120 << 16
    assert wheel_wparam(-120, 8) == (0xFF88 << 16) | 8


def test_key_lparam():
    assert key_lparam(0x1C, False, True) == 1 | (0x1C << 16)
    lp = key_lparam(0x1C, True, False)
    assert lp & (1 << 24) and lp & (1 << 30) and lp & (1 << 31)


def test_char_for():
    assert char_for(0x41, False, False) == "a"
    assert char_for(0x41, True, False) == "A"
    assert char_for(0x41, True, True) == "a"
    assert char_for(0x31, True, False) == "!"
    assert char_for(0x0D, False, False) == "\r"
    assert char_for(0x70, False, False) is None  # F1


def test_window_score_minimized_matches():
    assert window_score(False, True, False, False, True, 900, 700, True) is not None
    assert window_score(True, False, True, False, True, 900, 700, True) is None
    assert window_score(True, False, False, True, True, 900, 700, True) is None
    assert window_score(True, False, False, False, True, 100, 700, True) is None
    visible = window_score(True, False, False, False, True, 900, 700, True)
    iconic = window_score(False, True, False, False, True, 900, 700, True)
    assert visible > iconic
