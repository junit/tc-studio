"""Render bounded chart definitions for the agent conversation UI."""

from __future__ import annotations

import json
from typing import Any


def render_chart(
    chart_type: str,
    title: str,
    labels: list[Any],
    data: list[Any],
    series_name: str | None = None,
    options: dict[str, Any] | None = None,
) -> str:
    """生成前端 MarkdownView 可渲染的 ECharts 代码块。"""
    chart_config: dict[str, Any] = {
        "type": str(chart_type).lower(),
        "title": str(title),
        "labels": list(labels),
        "data": list(data),
    }
    if series_name:
        chart_config["seriesName"] = str(series_name)
    if options and isinstance(options, dict):
        chart_config["options"] = options
    return f"\n```echarts\n{json.dumps(chart_config, ensure_ascii=False, indent=2)}\n```\n"


__all__ = ["render_chart"]
