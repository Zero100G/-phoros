"""Calibration fit, file formats and the store."""

import json

import numpy as np
import pytest

from phoros.calibration import (
    CalibrationError,
    CalibrationStore,
    fit_points,
    merge,
    parse_csv,
    parse_document,
    to_csv,
)

NAMES = ["CH1", "CH2"]
ADDR = {"CH1": "101", "CH2": "102"}


def doc(points, units="bar", active="A", name="A"):
    return {"format": "phoros-calibration", "channels": {
        "CH1": {"units": units, "active": active,
                "calibrations": [{"name": name, "points": points}]}}}


def test_two_points_exact():
    f = fit_points([(0.0, 1.0), (2.0, 5.0)])
    assert f.gain == pytest.approx(2.0) and f.offset == pytest.approx(1.0)
    assert f.r2 == pytest.approx(1.0) and f.max_error < 1e-12


def test_ten_noisy_points_least_squares():
    rng = np.random.default_rng(0)
    x = np.linspace(-1, 1, 10)
    y = 3.0 * x - 0.5 + rng.normal(0, 0.01, 10)
    f = fit_points(list(zip(x, y)))
    g, o = np.polyfit(x, y, 1)
    assert f.gain == pytest.approx(g) and f.offset == pytest.approx(o)
    assert 0.99 < f.r2 < 1.0
    assert f.max_error == pytest.approx(max(abs(r) for r in f.residuals))


@pytest.mark.parametrize("pts, msg", [
    ([(1, 1)], "at least 2"),
    ([(1, 1), (1, 2)], "same"),
    ([(i, i) for i in range(11)], "at most 10"),
    ([(0, 1), (1, 1)], "gain would be zero"),
    ([(0, float("nan")), (1, 1)], "finite"),
])
def test_bad_points(pts, msg):
    with pytest.raises(CalibrationError, match=msg):
        fit_points(pts)


def test_document_by_name_or_address_and_unknown():
    chans, _ = parse_document(doc([[0, 0], [1, 2]]), NAMES, ADDR)
    assert chans["CH1"].active_fit().gain == pytest.approx(2)
    d = doc([[0, 0], [1, 2]])
    d["channels"]["102"] = d["channels"].pop("CH1")
    assert "CH2" in parse_document(d, NAMES, ADDR)[0]
    d["channels"]["CH9"] = {}
    with pytest.raises(CalibrationError, match="unknown channel"):
        parse_document(d, NAMES, ADDR)
    chans, warnings = parse_document(d, NAMES, ADDR, strict=False)
    assert "CH2" in chans and "CH9" in warnings[0]


def test_document_errors():
    with pytest.raises(CalibrationError, match="does not exist"):
        parse_document(doc([[0, 0], [1, 2]], active="B"), NAMES)
    with pytest.raises(CalibrationError, match="CH1 / A"):
        parse_document(doc([[0, 0]]), NAMES)
    with pytest.raises(CalibrationError, match="not a phoros"):
        parse_document({"format": "other", "channels": {}}, NAMES)


def test_csv_round_trip():
    text = "channel,calibration,raw,reference,units\nCH1,A,0,1,bar\nCH1,A,1,3,bar\n101,B,0,0,\n101,B,2,1,\n"
    chans, _ = parse_csv(text, NAMES, ADDR)
    ch = chans["CH1"]
    assert ch.units == "bar" and ch.active == "A"
    assert [c.name for c in ch.calibrations] == ["A", "B"]
    assert ch.get("B").fit().gain == pytest.approx(0.5)
    again, _ = parse_csv(to_csv(chans), NAMES, ADDR)
    assert again["CH1"].get("A").points == ch.get("A").points


def test_csv_name_only_row():
    chans, _ = parse_csv("channel,calibration,raw,reference,units,label\nCH2,,,,mm,Stroke\n", NAMES)
    assert chans["CH2"].label == "Stroke" and chans["CH2"].units == "mm"
    assert not chans["CH2"].calibrations
    again, _ = parse_csv(to_csv(chans), NAMES)
    assert again["CH2"].label == "Stroke"


def test_csv_needs_columns():
    with pytest.raises(CalibrationError, match="missing reference"):
        parse_csv("channel,calibration,raw\nCH1,A,1\n", NAMES)


def test_merge_replaces_same_name_and_keeps_others():
    base, _ = parse_document(doc([[0, 0], [1, 2]]), NAMES)
    new, _ = parse_document(doc([[0, 0], [1, 4]], units="", active="", name="A"), NAMES)
    out = merge(base, new)
    assert out["CH1"].units == "bar" and out["CH1"].active == "A"
    assert out["CH1"].active_fit().gain == pytest.approx(4)
    assert base["CH1"].active_fit().gain == pytest.approx(2)  # input untouched


def test_store_saves_reloads_and_applies(tmp_path):
    path = tmp_path / "cal.json"
    s = CalibrationStore(path, NAMES, ADDR)
    s.replace(doc([[0, 1], [1, 3]]))
    s2 = CalibrationStore(path, NAMES, ADDR)
    gain, offset = s2.arrays()
    np.testing.assert_allclose(gain, [2, 1])
    np.testing.assert_allclose(offset, [1, 0])
    assert s2.units(["V", "V"]) == ["bar", "V"]
    saved = json.loads(path.read_text())
    assert saved["channels"]["CH1"]["calibrations"][0]["gain"] == pytest.approx(2)


def test_store_rejects_bad_document_and_keeps_old(tmp_path):
    s = CalibrationStore(tmp_path / "cal.json", NAMES)
    s.replace(doc([[0, 1], [1, 3]]))
    with pytest.raises(CalibrationError):
        s.replace(doc([[0, 1]]))
    assert s.arrays()[0][0] == pytest.approx(2)


def test_broken_file_does_not_stop_logging(tmp_path):
    path = tmp_path / "cal.json"
    path.write_text("{not json")
    s = CalibrationStore(path, NAMES)
    assert "cannot load" in s.load_error
    assert s.arrays()[0].tolist() == [1, 1]


def test_channel_labels():
    d = {"channels": {"CH1": {"label": "  Inlet   pressure "}}}
    chans, _ = parse_document(d, NAMES)
    assert chans["CH1"].label == "Inlet pressure"
    with pytest.raises(CalibrationError, match="both be called 'CH2'"):
        parse_document({"channels": {"CH1": {"label": "CH2"}}}, NAMES)
    with pytest.raises(CalibrationError, match="both be called"):
        parse_document({"channels": {"CH1": {"label": "A"}, "CH2": {"label": "a"}}}, NAMES)
    s = CalibrationStore(None, NAMES)
    s.replace(d)
    assert s.labels() == ["Inlet pressure", "CH2"]
