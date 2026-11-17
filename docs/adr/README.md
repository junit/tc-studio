# Architecture Decision Records

本目录记录 TC Studio（兼容旧 TIM Studio/Nova）的重要架构决策。

## 索引

| ADR | 标题 | 状态 | 日期 |
| --- | --- | --- | --- |
| [0001](0001-persistence-and-task-backend.md) | 持久化分层与任务后端演进 | Accepted（分阶段实施） | 2026-11-07 |
| [0002](0002-tc-studio-namespace-compatibility.md) | TC Studio 命名空间迁移与 TIM 兼容窗口 | Accepted | 2026-11-08 |
| [0003](0003-mcp-automatic-package-builds.md) | MCP 包自动准备与个人使用分层 | Accepted（标准公开 npm / wheel-only PyPI 已实现） | 2026-11-15 |
| [0004](0004-script-skills-and-skill-packages.md) | 脚本技能、技能包与 MCP 的独立契约 | Accepted（已实现，本地验收通过） | 2026-11-17 |

## 状态说明

- **Proposed**：方案讨论中，尚未作为实施约束。
- **Accepted**：方案已经确定，后续实现应遵守。
- **Deprecated**：不再推荐，但历史原因仍保留。
- **Superseded**：被新的 ADR 替代。
- **Rejected**：评估过但明确不采用。
