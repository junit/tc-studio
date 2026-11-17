# 技能形态命名切换、迁移与恢复

日期：2026-11-17。对应 [ADR-0004](adr/0004-script-skills-and-skill-packages.md)。
这是一次破坏性接口升级；保留已有数据，不提供旧接口、工具名或能力标识别名。

## 切换范围

| 原契约 | 当前契约 | 数据处理 |
| --- | --- | --- |
| save_skill / list_skills / run_skill | save_script_skill / list_script_skills / run_script_skill | 更新第一方工具注册、提示词和调用方；历史聊天保留原文 |
| list_extensions / use_extension 模型工具 | list_skill_packages / use_skill_package 与 list_mcp_connections / use_mcp_connection | 按领域独立构建工具，不再混用单一执行器 |
| skills 能力 | script_skills | 策略 schema 升级到 4，保留启停状态 |
| extensions 能力 | skill_packages 与 mcp | 拆分启停；原 skills 或 extensions 任一禁用，均禁用 skill_package_scripts |
| legacy-description 参数格式 | description-map | 只改格式标识，保持参数说明语义；不是 JSON Schema 强校验 |
| bot_skills / bot_skill_versions 表 | bot_script_skills / bot_script_skill_versions | ALTER TABLE 保留身份、主键、版本和源码摘要 |
| 包资产 kind=skill | kind=skill_package | 重建 CHECK 约束，保留资产 ID、版本、安装、绑定及关联外键 |
| 验证 target.kind=legacy / package | script_skill / skill_package | 保留原 target 与结果，迁移检索键；旧记录不标记匹配当前契约；在途旧验证终结为 failed / contract_migrated |
| /api/agent/bots/{id}/skills | /api/agent/bots/{id}/script-skills | 旧路由删除 |
| /api/extensions/skills、/legacy/bots/... | /api/extensions/skill-packages、/script-skills/bots/... | 旧路由删除；市场也统一 skill-packages |

源码继续存放在文件层，按完整身份隔离。访问已有脚本和历史版本时，迁移读者只从同一身份的旧 skills 目录解析与记录 SHA-256 匹配的源码，发布到 script_skills 下的不可变文件。
SQL 定义不会混入源码。JSON 元数据只作一次性迁移源，迁移后不继续双写；公共智能体的无归属根目录不会自动变为其他用户的个人脚本。

## 升级前

1. 将新旧调用契约列入同一发布批次：后端、静态前端、自动化 API 客户端、定制提示词和外部脚本。开发者手写的历史提示词若引用旧工具，需要同步更新；不改写用户历史消息。
2. 停止接收新 Agent 任务，等待或明确终止已有 Agent、包脚本、验证、导入和后台 worker。停止所有旧服务进程，禁止旧版本与新版本共用数据库混跑。
3. 在服务停止后备份 SQLite、数据与包 Blob 目录、部署配置和加密主密钥。数据库、源码及 Blob 是成对备份；有 WAL 时使用 SQLite backup API 或先完成安全 checkpoint，再复制。不要只复制一个正在写的 .db 文件。
4. 保存代码/静态产物版本和数据目录的绝对路径。既有扩展包记账绑定数据库和包根目录；恢复时使用匹配的路径、配置及密钥，不在此次升级中同时搬迁数据目录。

这些步骤是部署操作说明；本轮开发和测试没有访问或迁移真实用户数据。

## 执行与核对

`initialize_database()` 在首次打开主库时执行脚本事实表和策略迁移，`ExtensionStore` 首次初始化执行包类型与验证历史迁移。
迁移使用写事务、持久化迁移标记和锁内复核，可重复启动；未知策略版本、损坏 JSON、新旧脚本事实表并存或外键异常会停止迁移，不默认放行。
脚本源码按需迁移时仍逐项校验原摘要，缺失或不匹配的源码不会执行。

先在备份副本上启动新版本并核对：

- 包/脚本数量、资产 ID、历史 revision、源码 SHA-256、安装版本及公共/个人关联一致。
- 同名脚本在 issuer、tenant、subject、智能体之间保持隔离；原先禁用的能力仍不可用。
- 当前接口和前端只产生新名称，旧工具未注册、旧路由未提供；schema_version=4，description-map 与 JSON Schema 各自保持原语义。
- 旧验证历史可查，旧活动验证不能继续执行，旧通过记录不被解释为新 Runner 已验证。
- 编辑使用 CAS，历史源码和回滚正确，包编辑保留所有其他文件；包安装不因发布版本而移动。

确认副本结果后，在正式维护窗口使用同一版本启动并迁移真实数据，再恢复新任务。首轮关注迁移错误、完整性错误、403/409 和旧客户端 404；不要通过临时恢复别名来掩盖未更新的调用方。

## 回退

回退需停止新版本的所有进程，并恢复**同一备份点**的数据库、源码、包 Blob、配置、主密钥和旧代码/静态产物。
不能只切回旧代码运行已经改名的数据库，也不能仅回滚数据库而保留升级后写入的源码或包目录。
升级之后产生的新版本、安装及写入需先另行备份，是否合并由维护者明确处理；不提供自动反向迁移或双写。

## 可复现开发验收

所有命令在仓库根目录执行，使用隔离源码副本和锁定虚拟环境；不会读实际用户 BOT/配置。

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_skill_forms.py
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q
rtk proxy node web/scripts/test-skill-forms.mjs
rtk proxy .venv/bin/python scripts/verify_skill_forms_ui.py
```

新进程迁移用例覆盖旧表、同身份名但不同 issuer/tenant 的脚本源码与历史、回滚和拒绝策略；另外覆盖空旧包表约束、已填充旧包表的版本/安装/绑定/记账/外键保留及验证记录迁移。实际结果见 [实施与验收](SKILL_FORMS_IMPLEMENTATION.md)。
浏览器验收使用临时 HTTP/SQLite 与真实受控 Python worker、固定市场响应；真实外部模型、云 API、生产数据迁移、容器/系统隔离按部署环境另行验收。
