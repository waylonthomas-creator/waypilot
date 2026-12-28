"""The overlay redraws only when the picture changes (GTK replaced by stand-ins)."""
from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock


def make_app(monkeypatch):
    gtk = MagicMock()
    gtk.Application = type("Application", (), {"__init__": lambda self, **_k: None})
    repo = SimpleNamespace(Gdk=MagicMock(), GLib=MagicMock(), Gtk=gtk, Gtk4LayerShell=MagicMock())
    for name, mod in {"gi": MagicMock(repository=repo), "gi.repository": repo, "cairo": MagicMock()}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "waypilot.overlay_hud", raising=False)
    app = importlib.import_module("waypilot.overlay_hud").SkydiveOverlayApp()
    sys.modules.pop("waypilot.overlay_hud", None)
    return app


def test_redraws_only_on_change(monkeypatch):
    app = make_app(monkeypatch)

    def tick(now, **state):
        app._state = {"now": now, "estop": False, "toast": None, "reticle": None, "dev_boxes": None,
                      "dev_boxes_hidden_until": 0.0, **state}
        return app._needs_redraw()

    toast = {"message": "hi", "expires_at": 105.0}
    assert tick(100, toast=toast)
    assert not tick(101, toast=toast)  # nothing new
    assert tick(106, toast=toast)  # it expired and must disappear
    assert not tick(107, toast=toast)
    assert tick(108, estop=True) and not tick(109, estop=True)
    click = {"expires_at": 111.0}
    assert tick(110, reticle=click) and tick(110.1, reticle=click)  # the click marker is animated
    boxes = {"expires_at": 130.0, "items": []}
    assert tick(120, dev_boxes=boxes) and not tick(121, dev_boxes=boxes)
    assert tick(129, dev_boxes=boxes) and tick(129.1, dev_boxes=boxes)  # fading out


def test_only_the_stop_notice_stays_on_screen(monkeypatch):
    app = make_app(monkeypatch)

    def texts(**state):
        app._state = {"now": 100.0, "estop": False, "toast": None, "reticle": None, "dev_boxes": None, **state}
        cr = MagicMock()
        cr.text_extents.return_value = SimpleNamespace(width=400.0)
        app._on_draw(None, cr, 1920, 1080)
        moves = [c.args for c in cr.move_to.call_args_list]
        return list(zip([c.args[0] for c in cr.show_text.call_args_list], moves[-1:], strict=False))

    assert texts() == []
    assert texts(toast={"message": "old", "expires_at": 99.0}) == []
    [(text, (x, y))] = texts(estop=True)
    assert "stopped" in text and "Left Ctrl + Left Win + U" in text
    assert 480 < x < 1440 and y > 900  # bottom center, away from window controls
