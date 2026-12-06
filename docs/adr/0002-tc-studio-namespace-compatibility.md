# ADR-0002：TC Studio 运行命名空间收口

- 状态：已完成
- 日期：2026-12-06
- 范围：应用运行时环境变量、SQLite 路径和部署目录

## 背景

产品名称已经是 TC Studio。腾讯云即时通信 IM 仍然使用 `TIM` 作为业务标识，
包括 IM API、`console.tim.qq.com` 和供应商协议字段。

研发期允许清理旧配置、旧数据库和旧运行目录，因此应用可以直接使用当前命名空间，
无需在运行期继续识别旧部署。

## 决策

应用自有运行配置统一使用 `TC_STUDIO_*` 前缀。常用配置包括：

- `TC_STUDIO_DATABASE_URL`
- `TC_STUDIO_SQLITE_PATH`
- `TC_STUDIO_CONFIG_PATH`
- `TC_STUDIO_DATA_DIR`
- `TC_STUDIO_STORAGE_DIR`
- `TC_STUDIO_RESULTS_DIR`
- `TC_STUDIO_APP_ENV`
- `TC_STUDIO_AUTH_ENABLED`
- `TC_STUDIO_AUTH_PROVIDER`
- `TC_STUDIO_AUTH_REQUIRED_ROLE`
- `TC_STUDIO_CODE_EXECUTOR_MODE`
- `TC_STUDIO_NSJAIL_*`
- `TC_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS`
- `TC_STUDIO_LOCAL_MODEL_ALLOWED_PORTS`

运行期只读取这些当前变量。`TIM_*`、无前缀旧变量以及旧数据库路径不会被自动发现、
转换或导入。直接启动 `app.py` 时，程序只会为缺失的 `TC_STUDIO_APP_ENV` 和
`TC_STUDIO_AUTH_ENABLED` 写入本地开发默认值。

`TIM` 作为即时通信 IM 的业务代码、接口标签、供应商域名和目录文件名继续保留。
OIDC 的 `OIDC_ISSUER_URL`、`OIDC_AUDIENCE`、`OIDC_CLIENT_ID` 和 `OIDC_JWKS_URL`
属于外部身份系统契约，继续使用外部约定的名称。

部署使用以下目录约定：

```text
/opt/tc-studio
/var/lib/tc-studio
/etc/tc-studio/tc-studio.env
tc-studio-api@.service
```

应用不会自动发现或合并 `tim.sqlite3`。清理旧数据后，当前 SQLite schema 直接创建
`tc_studio.sqlite3` 和当前运行目录。

## 清理结果

- 删除 `TIM_*` 和无前缀变量读取回退。
- 删除旧 namespace 自动迁移脚本和旧迁移测试。
- 更新 Docker、Compose、脚本、测试和运行手册，只保留 `TC_STUDIO_*`。
- 保留腾讯云 IM 的 `TIM` 业务标识和外部供应商协议。

## 验证

- canonical namespace 测试确认只读取 `TC_STUDIO_*`。
- 本地开发启动测试确认默认值只写入 canonical 变量。
- SQLite 和多进程验收脚本只使用 canonical 路径变量。
