"""The overlay redraws only when the picture changes (GTK replaced by stand-ins)."""
from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock


def test_redraws_only_on_change(monkeypatch):
    gtk = MagicMock()
    gtk.Application = type("Application", (), {"__init__": lambda self, **_k: None})
    repo = SimpleNamespace(Gdk=MagicMock(), GLib=MagicMock(), Gtk=gtk, Gtk4LayerShell=MagicMock())
    for name, mod in {"gi": MagicMock(repository=repo), "gi.repository": repo, "cairo": MagicMock()}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "waypilot.overlay_hud", raising=False)
    app = importlib.import_module("waypilot.overlay_hud").SkydiveOverlayApp()
    sys.modules.pop("waypilot.overlay_hud", None)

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
