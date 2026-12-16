import pytest

from phoros.config import from_dict, load


def test_defaults_give_five_channels():
    cfg = from_dict({})
    assert [c.address for c in cfg.channels] == ["101", "102", "103", "104", "105"]


def test_example_config_loads():
    from pathlib import Path

    cfg = load(Path(__file__).parent.parent / "config.example.toml")
    assert len(cfg.channels) == 5
    assert cfg.channels[4].options == {"transducer": "TC", "type": "K"}


@pytest.mark.parametrize("bad", [
    {"acquisition": {"sample_rate_hz": 0}},
    {"driver": {"type": "daq970a"}},
    {"channels": [{"address": "101", "name": "a"}, {"address": "101", "name": "b"}]},
    {"storage": {"nonsense": 1}},
])
def test_invalid_config_rejected(bad):
    with pytest.raises(ValueError):
        from_dict(bad)
