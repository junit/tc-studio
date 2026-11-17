# MCP npm / PyPI 自动构建器

更新：2026-11-16。**标准公开包的自动构建已实现**；适用单机、多进程、共享 SQLite 和同一个 Docker daemon。具体回归结果见 [收尾清单](EXTENSION_CLOSEOUT.md)。Linux / OIDC 最终验收、多主机与多 Pod 仍按原计划后置。

## 用户怎样使用

**发现 MCP → 添加 → 系统准备 → 配置使用 → 连接并读取工具 → 选择工具并用于当前智能体。**

标准 npm / PyPI 包不再要求管理员逐包制作模板。首次添加登记后台任务，页面显示等待、解析下载、安装和保存进度；关闭页面只停止前端等待，重开“我的连接”可以继续查看。取消添加撤销本人的安装意图，最后一名等待者取消时才终止实际构建。

没有市场条目时，在“我的连接”展开“从 npm / PyPI 包添加”，填写包名和版本。通常自动识别入口；多个入口有歧义时，错误给出可选名称，在可选启动参数中填写入口后添加。参数使用 JSON 字符串数组，凭据只填写**环境变量名称**，真实值在准备好的个人连接中单独保存。

“已添加”只表示个人连接已保存，**构建成功不等于 MCP 握手成功，也不授予工具权限**。连接设置显示实际固定的包版本；用户仍需连接、读取目录、选择工具。写入和删除操作沿用原来的确认门禁，不需要启动监听。

## 本期支持范围

| 包的情况 | 当前行为 |
|---|---|
| 官方 npm 索引发布，标准 semver 依赖，有可确定的 Node 入口 | 自动解析依赖锁、下载、禁用 lifecycle 安装，保存固定镜像；运行时直接执行已安装入口 |
| PyPI 包及全部依赖有目标 Linux 平台 wheel，声明 console script | 自动下载 wheel、生成固定版本与 SHA-256 的锁，完全离线安装，再生成不在构建期导入包的启动器 |
| `latest` / 版本范围 | 首次**解析完成**就把完整锁存入 SQLite；后续安装重试复用原锁。解析未完成就失败时，尚无完整锁，重试需要重新解析 |
| 已有同规格成功构建 | 同一 issuer / tenant 内复用；每人创建自己的连接，凭据、目录、工具策略和智能体关联独立 |
| 市场已有管理员登记的匹配固定模板 | 继续使用原模板，模板版本更新机制保持兼容 |
| npm Git / file / workspace 依赖、需要 lifecycle / node-gyp、Python sdist / editable / VCS | 标准路径不支持，不回退到宿主安装；管理员可按原固定镜像方式适配 |
| 浏览器、系统软件、私有索引、私有包、GPU / 设备 | 后续专用 profile；当前通用构建不自动提供 |
| 包需要永久业务文件或常驻进程状态 | 仍需专用持久资源适配；当前运行根目录只读，`/tmp` 临时，按需容器不保证跨调用进程内状态 |
| 任意 `npx` / `uvx` shell、`sh -c`、Dockerfile、挂载或宿主命令 | 不接受；标准 `mcpServers` 命令 JSON 转换仍为后续增强，当前使用包名、版本、入口、参数的结构化入口 |

### 运行镜像缺失时的恢复

从 npm / PyPI 自动构建的个人连接丢失运行镜像后，会自动登记 `artifact_repair` 意图，沿用原来的完整依赖锁、基础镜像摘要、平台、入口、参数、凭据名称和运行网络重新下载、构建。发布事务只更新原连接的产物引用和版本，个人凭据、工具策略及智能体关联保留；不会再创建一份同名连接。

共享模板除 `market_package` 外，还必须能在本空间的既有成功构建中找到完全匹配的镜像、命令、凭据名称、网络及完整依赖锁，才会登记 `template_repair` 意图。恢复后原子更新模板版本及仍引用旧版本的个人连接。单有目录包名/版本不足以还原手工镜像，不按 `latest` 或版本范围重新选取依赖，也不猜测自定义入口与参数。

两种恢复都返回本人任务 ID，连接页面轮询；完成后自动刷新原连接并重新读取目录。关闭或切换页面只停止本页等待；后台任务仍按既有取消/重试、租约和配额约束运行。恢复后的工具目录仍按原定义摘要检查许可，改变的定义不会自动获准。

没有可验证构建配方和完整锁的手工模板返回明确的镜像缺失错误，由管理员恢复已批准镜像或保存新的模板版本。裸 `sha256:...` 是本机 image config ID，没有下载仓库信息，不能直接执行 `docker pull`。构建器会自动拉取部署已固定摘要的基础镜像，但不会根据任意运行镜像、命令字段推断下载或执行行为。

“通用”指按包规范解析，不硬编码 MCP 包名，不承诺任意软件都能成为可运行 MCP。Python 适配实际使用 pip 的 wheel-only / hash 校验流程；`uvx` 是上游启动方式，不是另一种传输协议。

## 下载与构建的实际隔离

```mermaid
flowchart LR
    U[添加包] --> S[SQLite 安装意图]
    S --> W[领取任务与续租]
    W --> C[断网非 root 容器]
    C --> L[回环索引代理]
    L --> B[有界 stdin stdout 下载请求]
    B --> H[后端 DNS IP TLS 网站规则校验]
    H --> R[官方 npm 或 PyPI]
    C --> I[固定锁与安装结果]
    I --> D[同一 Docker daemon 保存镜像]
    D --> P[原子创建个人连接]
    P --> A[用户连接与选择工具]
```

npm / pip 运行在 `--network=none` 容器。它们只能请求容器内 `127.0.0.1` 的可信代理；代理通过有界 JSON 消息向后端请求文件。后端只允许 `registry.npmjs.org`、`pypi.org`、`files.pythonhosted.org` 的相应包路径，再应用现有完整身份网站规则、DNS / IP 固定和 TLS 校验。禁止任意重定向，不使用 MCP 客户端证书下载公开软件。

容器不接收宿主挂载、Docker socket、TC Studio 配置、数据库或个人业务密钥。控制端通过 `docker cp` 只复制可信辅助程序和结构化规格。npm 使用 `--ignore-scripts`；PyPI 只收 wheel，安装用 `--no-index --no-deps --require-hashes`，构建期间不导入下载模块。

归档检查不在宿主随意解包：先限制 gzip 展开量再读取 tar，避免 PAX / 长文件名头先分配巨量内存；wheel 在创建 ZipInfo 对象前检查中心目录。拒绝路径跳转、链接、特殊文件和过高压缩比。

当前执行器是受限 Docker 容器和 `docker commit`，**不是已经部署 rootless BuildKit**。基础镜像固定到 OCI index 摘要和目标平台；产物记录完整锁、材料 SHA-256、实际版本、recipe、平台和本地 image config ID。运行用该 ID 与 `--pull=never`，不把本地 ID 冒称 registry manifest digest。运行时显式覆盖镜像 ENTRYPOINT，防止基础入口叠加在批准命令前面。

## 单机多进程与生命周期

| SQLite 表 | 事实 |
|---|---|
| `extension_package_builds` | 规范化规格、profile、阶段、owner lease、generation、心跳、尝试次数、产物引用与安全错误 |
| `extension_build_resolutions` | 首次完整依赖锁；安装失败、租约回收后的重试沿用同一锁 |
| `extension_build_intents` | 完整 issuer / tenant / subject、个人名称、个人状态和最终连接 |
| `extension_build_artifacts` | 固定运行定义、锁与材料清单、解压计量、镜像标签与 image config ID |

请求键包含 issuer / tenant、结构化包规格和固定 profile。相同公开规格可去重；只有自己安装成功的产物才能被个人连接引用，知道他人的产物 ID 不能取得使用资格。私有来源未接入，不会回退成公共缓存。

领取、续租、取消、结果发布和个人连接创建都是短事务，事务内不做网络或 Docker I/O。每个 HTTP 进程可启动 worker，共享数据库限制全局实际构建 2 个。lease 20 秒有效、每秒续租；发布必须同时匹配任务 ID、lease、generation、期限和有效等待者。检查当前时间在取得 SQLite 写事务后进行，等待写锁期间已经过期的 owner 不能续租、完成或以失败结果覆盖当前状态。

统一元数据记账版本 **1.7** 将上述四表纳入记录数与元数据容量。个人安装意图按完整 issuer / tenant / subject 计量；构建、依赖锁和产物按 issuer / tenant 的共享作用域计量，并计入部署总量。终态错误、个人连接引用等有界字段提前预留，保证达到配额时仍可取消和记录失败。首次初始化 `ExtensionStore` 先建构建表，再在写事务内升级并重算存量账本；后续打开不重复计费。超过上限的增长整笔回滚，现存超额数据仍可删除或收缩。逻辑计量与下文的 Docker 缓存解压计量分别约束元数据和材料，均不是全盘硬限额。

取消最后一名等待者先失效数据库代次，再取消执行。超时、取消、lease 丢失或服务关闭时都显式 `docker rm -f`，不把终止 Docker 客户端当成容器已停止。标签保存数据库实例、任务、代次、lease 与绝对到期时间；janitor 也会清理失去 lease 的孤儿。

缓存回收先在 SQLite 标记 `collecting`，阻止新增引用，再在事务外删除本实例构建标签；保存引用和回收共享写事务围栏。活动连接、排队者保护缓存，无引用内容保留至少 24 小时。镜像保存与 SQL 发布之间崩溃的孤儿可由标签和期限识别。不会调用全局 `docker system prune` 或强制删除别人的镜像。

个人连接逻辑删除并越过元数据保留期后，回收在同一事务内解除终态安装意图的 `asset_id` 外键，再删除资产，保留 `removed` 历史；仍有非终态意图的资产继续受保护。其他用户引用同一产物不受影响，旧发布和状态轮询不会重新创建已删除的个人连接。

## 默认限额和部署配置

| 项目 | 当前值 |
|---|---|
| 实际构建总期限 | 10 分钟 |
| 构建容器 | uid/gid 65534，无 capabilities，no-new-privileges，768 MiB，1 CPU，64 PID，nofile 256 |
| 容器临时空间 | 192 MiB tmpfs，无宿主挂载 |
| 单下载 / 总下载 | 48 MiB / 256 MiB，请求最多 1024 次 |
| 归档 | npm 单归档展开最多 128 MiB；总成员解压计量 768 MiB；最多 20000 文件，压缩比最多 500 |
| 依赖数量 | npm 锁最多 512 项，PyPI 最多 256 wheel |
| 队列 / 个人活动等待 | 全局 32 / 每人 4；每人最多保留 32 个安装规格 |
| 缓存 | 最多 256 个规格，默认 4 GiB **解压数据计量**；不是 Docker 全部基础镜像和磁盘占用的硬配额 |

`TC_STUDIO_EXTENSION_DOCKER_ENABLED=true` 时，`TC_STUDIO_MCP_BUILD_ENABLED` 默认 `true`。控制端需要 Docker CLI 和同一 daemon 的授权访问；不会向子容器开放控制端 socket。现有 Compose 不会因打开开关而自动给主应用挂载宿主 socket。

可选配置：

```text
TC_STUDIO_MCP_BUILD_ENABLED=true
TC_STUDIO_MCP_BUILD_PLATFORM=linux/arm64
TC_STUDIO_MCP_BUILD_CACHE_BYTES=4294967296
TC_STUDIO_MCP_BUILD_RUNTIME_NETWORK=none
TC_STUDIO_MCP_BUILD_NPM_IMAGE=node@sha256:...
TC_STUDIO_MCP_BUILD_PYPI_IMAGE=python@sha256:...
```

平台未指定时按本进程架构选择 `linux/amd64` 或 `linux/arm64`。基础镜像默认值已经固定，不需要普通用户填写；管理员覆盖也必须给准确摘要。

**下载与运行网络分开。** 下载沿用「配置 → 网络访问 → 技能来源与 MCP HTTP」规则；遇到可信代理 Fake-IP 时，可在部署级准确私网例外批准三个包源，不能因此全放开私网。业务运行默认断网；需要网络的 MCP 必须由管理员批准隔离网络并设 `TC_STUDIO_MCP_BUILD_RUNTIME_NETWORK`，名字还必须属于 `TC_STUDIO_EXTENSION_DOCKER_NETWORKS`。stdio 容器直接业务流量不属于后端 HTTP URL 规则的逐请求管理。

## 接口与实现入口

```json
{
  "name": "世界时间",
  "package": {
    "registry_type": "pypi",
    "identifier": "mcp-server-time",
    "version": "latest",
    "entrypoint": "",
    "arguments": ["--local-timezone=Asia/Shanghai"],
    "secret_env_names": []
  }
}
```

| 接口 | 语义 |
|---|---|
| `POST /api/extensions/mcp/installations` | 202，`{"installation": ...}`；同身份同规格幂等，不同步等待构建 |
| `GET /api/extensions/mcp/installations` | 本人 `items` 和部署 `enabled`；不暴露其他等待者、内部锁或原始日志 |
| `GET /api/extensions/mcp/installations/{id}` | 本人当前阶段、错误和最终连接 ID |
| `POST .../{id}/cancel` | 取消本人等待；关闭页面不会调用 |
| `POST .../{id}/retry` | 202，返回同一安装记录，保留已固定锁 |
| `POST /api/extensions/market/mcp/add` | HTTP / 已匹配模板直接返回 asset；标准包可返回 202 installation，仍重读 Registry 版本与 option |

实现入口：`core/extensions/build_specs.py`、`build_schema.py`、`builds.py`、`build_recipes.py`、`build_helpers/`、`build_worker.py`、`build_maintenance.py`。`quotas.py` 管理统一记账，`retention.py` 处理资产保留清理；`stdio.py` 统一解析模板与个人产物，`app.py` 管理 worker；前端集中在 `McpPackageInstallPanel.tsx`。

## 验收与剩余边界

回归入口：`tests/test_extensions_package_builds.py`、`test_extensions_package_build_api.py`、`web/scripts/test-mcp-package-builds.mjs`。真实 Docker / 上游包验收：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py \
  /绝对路径/tim/.venv/bin/python scripts/acceptance_mcp_package_builds.py
```

可信 Fake-IP 测试可附加 `--approve-test-proxy-dns`，只在一次性测试环境批准包源，不改开发者数据库。脚本含 npm / PyPI 各两个真实包、安装前中断后的同锁重试、缓存复用、个人权限、实际运行中取消与清理；另以恶意 lifecycle 包检查脚本未执行、宿主测试密钥未进入镜像。实际回收检查覆盖旧 lease 删除／有效 lease 和其他实例保护、活连接保护缓存、无引用且过保留期后 Docker 标签及锁元数据清理。浏览器使用合成执行结果验证产品流程，不冒充外部包执行。

未来增强：标准命令 JSON 导入、私有包认证、系统依赖 / 安装脚本 profile、受控持久文件、软件版本检查与明确升级 / 回退。当前不自动升级，不承诺重建字节完全相同；固定锁、材料摘要和既有镜像固定运行分别记录。Docker 全局磁盘、生产 Linux 隔离和各工具业务正确性仍各自验收。

## 一手依据

- [npm ci](https://docs.npmjs.com/cli/v11/commands/npm-ci)、[npm exec](https://docs.npmjs.com/cli/v11/commands/npm-exec)
- [pip download](https://pip.pypa.io/en/stable/cli/pip_download/)、[哈希安装](https://pip.pypa.io/en/stable/topics/secure-installs/)
- [Docker commit](https://docs.docker.com/reference/cli/docker/container/commit/)、[运行限制](https://docs.docker.com/engine/containers/resource_constraints/)
- [BuildKit rootless](https://github.com/moby/buildkit/blob/master/docs/rootless.md) 是后续选项，不是当前已部署事实。
