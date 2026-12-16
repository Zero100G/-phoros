from phoros.config import from_dict
from phoros.dashboard.app import _fmt, create_app


def test_app_builds():
    app = create_app(from_dict({}))
    assert app.layout is not None


def test_format():
    assert _fmt(None) == "—"
    assert _fmt(1.23456) == "1.2346"
    assert _fmt(1e-6) == "1.0000e-06"
