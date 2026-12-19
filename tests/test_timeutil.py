import pytest

from timesheet.timeutil import parse_hhmm


@pytest.mark.parametrize(
    ("value", "minutes"),
    [
        ("0:00", 0),
        ("09:00", 540),
        ("9:05", 545),
        ("23:59", 1439),
        (" 9:00 ", 540),
    ],
)
def test_parse_hhmm_accepts_valid_times(value, minutes):
    assert parse_hhmm(value) == minutes


@pytest.mark.parametrize(
    "value",
    ["25:00", "9:75", "-1:30", "9", "", "9:5", "9:00:00", "ab:cd", "24:00", "٩:00"],
)
def test_parse_hhmm_rejects_malformed_times(value):
    with pytest.raises(ValueError) as excinfo:
        parse_hhmm(value)
    message = str(excinfo.value)
    assert repr(value) in message
    assert "expected HH:MM" in message


def test_parse_hhmm_rejects_non_string():
    with pytest.raises(ValueError, match="expected HH:MM"):
        parse_hhmm(None)  # type: ignore[arg-type]
