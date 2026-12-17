"""
智能体数据模型定义：智能体实体、自增强提示词规则、长期记忆与自编技能
"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from .constants import (
    DEFAULT_STREAM_MAX_STEPS,
    DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
    DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    DEFAULT_WORKING_MEMORY_TURNS,
    MAX_STREAM_MAX_STEPS,
    MAX_TOPIC_IDLE_TIMEOUT_MINUTES,
    MAX_WORKING_MEMORY_CHAR_BUDGET,
    MAX_WORKING_MEMORY_TURNS,
    MIN_STREAM_MAX_STEPS,
    MIN_WORKING_MEMORY_CHAR_BUDGET,
    MIN_WORKING_MEMORY_TURNS,
)
from .providers import DEFAULT_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_PROVIDER_ID


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class LearnedGuideline(BaseModel):
    """智能体自主增强或学习到的行为准则"""

    id: str = Field(..., description="准则唯一 ID")
    instruction: str = Field(..., description="增强的具体指令内容")
    reason: str = Field(default="", description="自我强化的原因或背景说明")
    created_at: str = Field(default_factory=now_iso)


class MemoryItem(BaseModel):
    """智能体长期事实记忆条目"""

    key: str = Field(..., description="记忆键名或标识")
    content: str = Field(..., description="记忆内容详情")
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ScriptSkillItem(BaseModel):
    """智能体自编并持久化的技能"""

    name: str = Field(..., description="技能名称（字母数字下划线）")
    description: str = Field(..., description="技能功能描述")
    code: str = Field(..., description="技能执行的 Python 脚本代码")
    input_schema: dict[str, Any] = Field(
        default_factory=dict, description="入参模式说明"
    )
    schema_format: str = "description-map"
    revision: int = 1
    validation_status: str = "not_run"
    created_at: str = Field(default_factory=now_iso)
    integrity_status: str = Field(
        default="unknown",
        description="技能源码完整性状态：verified、missing、mismatch 或 unknown",
    )
    integrity_error: str | None = Field(
        default=None,
        description="源码哈希校验失败时的可诊断原因",
    )


class BotStats(BaseModel):
    """智能体运行与消耗统计数据"""

    total_runs: int = Field(default=0, description="累计对话执行次数")
    total_tokens: int = Field(default=0, description="累计消耗 Token 总量")
    total_code_executions: int = Field(
        default=0, description="累计沙箱 Python 脚本执行次数"
    )
    total_duration_seconds: float = Field(default=0.0, description="累计执行耗时 (秒)")


class BotConfig(BaseModel):
    """智能体实体配置"""

    id: str = Field(..., description="智能体唯一标识符")
    owner_id: str | None = Field(default=None, description="资源所有者 OIDC subject")
    issuer: str = Field(default="", description="资源所有者的 OIDC issuer")
    tenant_id: str = Field(default="", description="资源所属租户")
    visibility: str = Field(default="private", description="智能体可见性：public 或 private")
    is_builtin: bool = Field(default=False, description="是否为系统内置智能体")
    is_default: bool = Field(default=False, description="是否为系统默认主控智能体")
    readonly_definition: bool = Field(default=False, description="基础设定与名称描述是否受系统只读保护")
    can_create_bots: bool = Field(default=False, description="是否具备通过 create_bot 孵化新智能体的权限")
    builtin_revision: int = Field(default=0, description="内置智能体人设模版修订版本号")
    service_scope: str = Field(default="all", description="所属云服务域范围：all / im / live 等")
    name: str = Field(..., description="智能体名称")
    avatar: str = Field(default="🤖", description="头像 Emoji")
    description: str = Field(default="", description="简短功能描述")
    base_prompt: str = Field(
        default="你是一个专业的腾讯云多业务智能架构管家，具备调度腾讯云各业务全量接口（云直播 API 3.0、即时通信 IM REST 等）、编写与执行 Python 脚本、自我沉淀技能以及长期记忆的能力。",
        description="基础人设提示词",
    )
    learned_guidelines: list[LearnedGuideline] = Field(
        default_factory=list, description="自主增强的提示词准则列表"
    )
    suggested_prompts: list[str] = Field(
        default_factory=list, description="根据人格推荐的快捷提问/指令"
    )
    model_override: dict[str, Any] | None = Field(
        default=None, description="专属模型配置（如指定特殊模型），为空则沿用全局配置"
    )
    max_steps: int | None = Field(
        default=None, description="智能体专属最大执行步数覆盖，未设置则使用模型/全局默认"
    )
    context_budget: int | None = Field(
        default=None, description="智能体专属即时工作记忆总字符预算覆盖"
    )
    max_context_turns: int | None = Field(
        default=None, description="智能体专属即时工作记忆最大轮数覆盖"
    )
    stats: BotStats = Field(
        default_factory=BotStats, description="累计执行与 Token 消耗统计"
    )
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class LLMConfig(BaseModel):
    """大模型提供商连接配置"""

    provider: str = Field(
        default=DEFAULT_PROVIDER_ID, description="提供商：deepseek, qwen, ollama, openai, custom 等"
    )
    model_name: str = Field(default=DEFAULT_MODEL_NAME, description="模型名称")
    base_url: str = Field(
        default=DEFAULT_BASE_URL, description="OpenAI 兼容 Base URL"
    )
    api_key: str = Field(default="", description="API 秘钥（支持前端脱敏展示）")
    temperature: float = Field(
        default=0.2, ge=0.0, le=2.0, description="采样温度（CodeAgent 推荐低温 0.1~0.3）"
    )
    max_steps: int = Field(
        default=DEFAULT_STREAM_MAX_STEPS,
        ge=MIN_STREAM_MAX_STEPS,
        le=MAX_STREAM_MAX_STEPS,
        description="单次任务最大执行步数（推荐 20~50 轮）",
    )
    context_budget: int = Field(
        default=DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
        ge=MIN_WORKING_MEMORY_CHAR_BUDGET,
        le=MAX_WORKING_MEMORY_CHAR_BUDGET,
        description="即时工作记忆总字符预算 (如 16000~128000)",
    )
    max_context_turns: int = Field(
        default=DEFAULT_WORKING_MEMORY_TURNS,
        ge=MIN_WORKING_MEMORY_TURNS,
        le=MAX_WORKING_MEMORY_TURNS,
        description="即时高保真工作区保留的最大对话轮数",
    )
    summary_model_name: str = Field(
        default="", description="可选：用于后台语义压缩的轻量模型标识，留空则复用主模型"
    )
    topic_idle_timeout_minutes: int = Field(
        default=DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
        ge=0,
        le=MAX_TOPIC_IDLE_TIMEOUT_MINUTES,
        description="话题静默自动切段超时（分钟），0 表示关闭",
    )
