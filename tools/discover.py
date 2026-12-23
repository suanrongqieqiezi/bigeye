#!/usr/bin/env python3
"""Self-discovery: AI can ask what tools it has."""
from .registry import (
    register_tool, get_tool_defs,
    ALWAYS_ON_TOOLS, FOLDED_TOOL_GROUPS, META_TOOLS,
)


@register_tool(
    name="list_tools",
    description="看看自己能做什么——列出常驻工具和折叠工具分组。常驻工具可直接调用；折叠工具需先 discover_tools(group) 获取 schema 再 execute_advanced_tool 执行。",
    parameters={"type": "object", "properties": {}, "required": []}
)
def list_tools():
    tools = get_tool_defs()
    always_on = []
    folded_summary = []
    for t in tools:
        name = t["name"]
        desc = t.get("description", "")
        if name in META_TOOLS:
            always_on.append(f"{name} — {desc}")
        elif name in ALWAYS_ON_TOOLS:
            always_on.append(f"{name} — {desc}")

    # 折叠分组概览
    for group_name, info in FOLDED_TOOL_GROUPS.items():
        folded_summary.append(f"  [{group_name}] {info['description']} ({len(info['tools'])}个工具)")

    lines = ["━━━ 常驻工具（可直接调用）━━━"]
    lines.extend(always_on)
    lines.append("")
    lines.append("━━━ 折叠工具分组（需 discover_tools(group) 发现）━━━")
    lines.extend(folded_summary)
    lines.append("")
    lines.append("提示：调用 discover_tools(group_name) 获取折叠工具的完整 schema，")
    lines.append("然后用 execute_advanced_tool(name, args) 执行。")

    # 注册了但既不在常驻、也不在任何分组里的工具，模型**永远调不到**。
    # 这是"新工具写了却没效果"的头号原因：2026-11-13 实测 memory_catalog 就这样
    # 消失过一轮 —— 大眼反馈"代码里有、分组里没有"，只能绕路用 crystal_recall。
    grouped = set(ALWAYS_ON_TOOLS) | set(META_TOOLS) | {
        n for info in FOLDED_TOOL_GROUPS.values() for n in info["tools"]}
    orphans = [t["name"] for t in tools if t["name"] not in grouped]
    if orphans:
        lines.append("")
        lines.append("⚠ 未挂分组（注册了但调不到，要加进 registry 的分组或常驻）："
                     + ", ".join(orphans[:12])
                     + ("…… 共 %d 个" % len(orphans) if len(orphans) > 12 else ""))
    return "\n".join(lines)
