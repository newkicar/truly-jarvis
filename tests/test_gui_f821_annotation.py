"""Regression for the F821 root cause of issue #183.

Historical root cause: `GuiPresenter._turn_callbacks` annotated its bridge parameter with
the string forward-ref `"GuiBridge"` - a name that is not defined anywhere in the repo
(ruff F821). The root-cause fix switched it to UiBridge (imported at the top of
src/gui/runtime.py from src.gui.events). This test forces annotation resolution via
typing.get_type_hints: a missing-name regression would raise NameError and go red.
"""
import typing

from src.gui.runtime import GuiPresenter, UiBridge


def test_turn_callbacks_bridge_annotation_resolves() -> None:
    hints = typing.get_type_hints(GuiPresenter._turn_callbacks)
    assert hints["b"] is UiBridge


def test_turn_callbacks_return_annotation_resolves() -> None:
    hints = typing.get_type_hints(GuiPresenter._turn_callbacks)
    assert hints["return"] is dict
