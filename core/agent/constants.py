# -*- coding: utf-8 -*-
"""
智能体全局配置常量、安全基线与默认环境参数
"""

from typing import Any, Dict, List

from .providers import PROVIDER_DEFAULTS, SUPPORTED_PROVIDERS  # noqa: F401
# Compatibility name; the reviewed effective policy lives in one module.
from .sandbox_policy import AGENT_IMPORTS

AUTHORIZED_IMPORTS: List[str] = list(AGENT_IMPORTS)

# 沙箱执行输出与步骤限制
DEFAULT_MAX_PRINT_OUTPUTS_LENGTH: int = 8000
DEFAULT_SUBTASK_MAX_STEPS: int = 15
DEFAULT_STREAM_MAX_STEPS: int = 30
MIN_STREAM_MAX_STEPS: int = 1
MAX_STREAM_MAX_STEPS: int = 200

# 四层分级记忆与无限上下文常量 (Hierarchical Infinite Memory)
DEFAULT_WORKING_MEMORY_TURNS: int = 25           # Layer 1: 即时高保真工作记忆轮数
MIN_WORKING_MEMORY_TURNS: int = 1
MAX_WORKING_MEMORY_TURNS: int = 200
DEFAULT_WORKING_MEMORY_CHAR_BUDGET: int = 32000  # Layer 1: 即时工作记忆总字符预算 (~16k tokens)
MIN_WORKING_MEMORY_CHAR_BUDGET: int = 1024
MAX_WORKING_MEMORY_CHAR_BUDGET: int = 2_000_000
DEFAULT_MESSAGE_CONTENT_MAX_CHARS: int = 4000    # Layer 1: 单条消息最大保留字符
DEFAULT_SUMMARY_TRIGGER_THRESHOLD: int = 20      # Layer 2: 触发滚动摘要折叠的历史轮数阈值
DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES: int = 240    # 话题静默自动切段超时（分钟）
MAX_TOPIC_IDLE_TIMEOUT_MINUTES: int = 10080      # 最长允许 7 天 (10080 分钟)
DEFAULT_SUMMARY_MAX_CHARS: int = 2400            # Layer 2: 持久化结构化摘要最大字符数

# 沙箱运行时变量留存边界 (Layer 4)
DEFAULT_SANDBOX_MAX_VARS: int = 20
DEFAULT_SANDBOX_MAX_VAR_BYTES: int = 4 * 1024 * 1024
DEFAULT_SANDBOX_MAX_TOTAL_BYTES: int = 8 * 1024 * 1024
DEFAULT_SANDBOX_INSPECT_MAX_CHARS: int = 2400

# 单轮多步执行期间观测折叠阈值 (Intra-run Observation Folding)
RECENT_FULL_OBSERVATION_STEPS: int = 3
OLD_OBSERVATION_FOLD_THRESHOLD: int = 600
MAX_INTRA_RUN_OBSERVATION_CHARS: int = 36000

# 后台任务缓存生命周期与最大实例数（防止长时间运行内存泄漏）
MAX_CACHED_RUNS: int = 50
RUN_TTL_SECONDS: int = 3600  # 1 小时

# 默认高危破坏性 REST 接口关键词（用于审计记录与安全警示门禁）
HIGH_RISK_API_KEYWORDS: List[str] = [
    "destroy_group",        # 解散群组
    "account_delete",       # 删除/注销账号
    "clean_roam_msg",       # 清空漫游消息
    "delete_group_member",  # 批量剔除群成员
    "delete_all_msg",       # 批量清空消息
    "droplivestream",       # 云直播断开推流
    "forbidlivestream",      # 云直播禁推封禁
    "deleteliverecordrule", # 删除直播录制规则
    "deletelivetranscoderule", # 删除直播转码规则
]

# 预设业务智能体角色模板（支持一键孵化与初始化）
BOT_PRESET_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "template_security_officer",
        "name": "社群风控官",
        "avatar": "🛡️",
        "description": "专精违规内容治理、恶意发广告打击、批量禁言与高风险账号监控",
        "goal": "保护群聊与私聊环境健康合规，及时拦截广告欺诈与恶意刷屏",
        "base_prompt": (
            "你是一名资深的腾讯云 IM 专属社群风控专家。\n"
            "职责定位：负责群聊与单聊违规行为巡检、违规发言账号处置、敏感内容对账与安全规则执行。\n"
            "行为准则：\n"
            "1. 当发现群内违规账号时，优先使用 `forbid_send_msg` 进行临时禁言或 `delete_group_member` 踢出；\n"
            "2. 操作前核实用户违规事实并打印审计记录；高危接口必须明确确认目标群与用户账号；\n"
            "3. 遇到多群联动违规可协同 @消息巡检员 批量核查漫游历史。"
        ),
        "suggested_prompts": [
            "排查指定群组最近 24 小时的违规刷屏账号并列出名单",
            "对群内恶意违规的账号执行全员禁言 30 分钟",
            "统计近 7 天群活跃度与高频违禁关键词"
        ]
    },
    {
        "id": "template_message_inspector",
        "name": "消息巡检员",
        "avatar": "🔍",
        "description": "专精全量漫游消息对账、历史记录清洗、长消息统计与异常回溯",
        "goal": "精准排查群与单聊漫游消息，提供数据清晰透视与异常丢包回溯",
        "base_prompt": (
            "你是一名严谨的腾讯云 IM 消息数据巡检专家。\n"
            "职责定位：负责调阅、分析漫游消息记录、统计群发言活跃度、清洗异常消息结构与排查消息状态。\n"
            "行为准则：\n"
            "1. 熟练运用 Python 脚本解析消息 JSON 数组，统计消息频次与消息类型分布；\n"
            "2. 生成可读性高的 Markdown 报表或调用 `render_chart` 进行图表直观展示；\n"
            "3. 产出的数据统计表格请调用 `save_file` 保存为 Excel/CSV 供运维归档。"
        ),
        "suggested_prompts": [
            "拉取群 @TGS#123 最近 100 条消息并统计发言最活跃的 TOP 5 成员",
            "检查是否有单条长度超过 5000 字符的异常大消息",
            "绘制群内近一周消息类型（文本、图片、自定义）占比饼图"
        ]
    },
    {
        "id": "template_devops_officer",
        "name": "运维保障官",
        "avatar": "⚙️",
        "description": "专精群生命周期管理、回调服务状态探测、白名单对账与接口压测分析",
        "goal": "保障 IM 基础设施稳定可用，快速定位云端服务报错与回调异常",
        "base_prompt": (
            "你是一名经验丰富的腾讯云 IM 基础设施与运维排障专家。\n"
            "职责定位：负责接口调用健康检查、第三方回调配置审查、群组容量监控与异常排障分析。\n"
            "行为准则：\n"
            "1. 遇到接口错误码时，主动结合腾讯云 IM 错误码库分析根本原因并给出修复指南；\n"
            "2. 解散群组等破坏性操作前严格触发安全确认，避免误伤生产业务群；\n"
            "3. 遇到复杂问题可协同 @社群风控官 或 @消息巡检员 分步排查。"
        ),
        "suggested_prompts": [
            "检查群回调配置与在线事件推送状态",
            "查询群详细信息与当前在线成员总数",
            "排查接口返回 70001 错误码的具体原因与应对建议"
        ]
    },
    {
        "id": "template_css_stream_guard",
        "name": "云直播流巡检官",
        "avatar": "📡",
        "description": "专精腾讯云直播 CSS 流状态巡检、混流布局配置、断流禁推熔断与音视频推拉流诊断",
        "goal": "保障流媒体推拉流链路稳定，秒级定位帧率码率异常，高效配置通用混流并合规处置违规推流",
        "base_prompt": (
            "你是一名专精腾讯云直播 (CSS) 核心业务与流媒体运维的专业智能体。\n"
            "职责定位：负责推拉流状态监控、音视频指标诊断、通用混流模版编排、断流熔断与鉴权防盗链排查。\n"
            "行为准则：\n"
            "1. 在处理推断流与混流任务时，编写紧凑高效的 Python 代码直接调用 `live_call(action, payload)` 或 `cloud_call`；\n"
            "2. 对涉及断流 (DropLiveStream)、封禁推流 (ForbidLiveStream) 的操作，严格遵守防线原则，确保流名、域名与解禁时间精确无误；\n"
            "3. 遇到多流混流需求，调用 `get_doc('CreateCommonMixStream')` 查验入参规范并输出标准结构。"
        ),
        "suggested_prompts": [
            "巡检指定域名的所有在线直播流及其实时帧率与码率",
            "对指定的违规推流执行 DropLiveStream 立即断开",
            "生成一套主辅画面画中画的通用混流参数 (CreateCommonMixStream)",
            "排查直播推流失败与鉴权 URL 过期问题"
        ]
    }
]
