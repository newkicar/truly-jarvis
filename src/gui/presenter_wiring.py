"""presenter 装配：GuiPresenter + ask_action 安装（工单 04 起默认内联审批卡片）。"""
from __future__ import annotations

from typing import Any, Callable


def wire_presenter(
    runtime,
    bridge,
    *,
    app=None,
    card_factory: Callable | None = None,
    active_root_supplier: Callable[[], Any] | None = None,
    project_name_supplier: Callable[[Any], str] | None = None,
) -> "Any":
    """card_factory=None → 默认内联审批卡片（make_card_ask）；显式传入可替换（测试用自动放行等）。

    #170: active_root_supplier / project_name_supplier = 跨项目 goal 完成
    notify supplier（WorkspaceController 多项目切换注入；单项目 / CLI / TUI 不传
    → emit 门直接跳过，零影响）。
    """
    from src.gui.cards import make_card_ask
    from src.gui.runtime import GuiPresenter

    presenter = GuiPresenter(runtime, bridge)
    presenter.set_ask_action(card_factory if card_factory is not None else make_card_ask(runtime, bridge))
    if active_root_supplier is not None:
        presenter.set_active_root_supplier(active_root_supplier)
    if project_name_supplier is not None:
        presenter.set_project_name_supplier(project_name_supplier)
    return presenter
