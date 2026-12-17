"""Aggregate agent HTTP routes and provide chat export and orchestration endpoints."""

import json
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from core.auth import CurrentUser, current_user, require_admin

from . import agent_dependencies
from .agent_bot_routes import router as bot_router
from .agent_chat_routes import router as chat_router
from .agent_dependencies import require_bot_access
from .agent_files import MAX_AGENT_EXPORT_BYTES
from .agent_files import router as files_router
from .agent_knowledge import router as knowledge_router
from .agent_lifecycle import router as lifecycle_router
from .agent_runtime_routes import router as runtime_router

router = APIRouter(prefix="/api/agent", tags=["AI BOT"])


@router.get("/bots/{bot_id}/export", dependencies=[Depends(require_bot_access)])
def export_bot_chat(
    bot_id: str,
    format: str = Query(default="markdown"),
    preview: bool = Query(default=False),
    user: CurrentUser | None = Depends(current_user),
):
    """一键导出当前智能体会话排障记录（支持 Markdown 与自包含单页交互式 HTML）"""
    import re
    import html as html_lib
    import tempfile
    import urllib.parse

    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    export_user_id = getattr(user, "subject", None)
    history = agent_dependencies.bot_manager.get_history(bot_id, limit=2000, user_id=export_user_id)
    if not history:
        raise HTTPException(status_code=400, detail="当前暂无会话排障记录可供导出")
    estimated_history_bytes = 0
    for message in history:
        estimated_history_bytes += len(str(message.get("content") or "").encode("utf-8"))
        try:
            estimated_history_bytes += len(
                json.dumps(message.get("metadata") or {}, ensure_ascii=False, default=str).encode("utf-8")
            )
        except (TypeError, ValueError):
            estimated_history_bytes = MAX_AGENT_EXPORT_BYTES + 1
        if estimated_history_bytes > MAX_AGENT_EXPORT_BYTES:
            raise HTTPException(status_code=413, detail="会话导出内容超过 100 MiB 安全上限")

    export_time = time.strftime("%Y-%m-%d %H:%M:%S")
    clean_bot_name = re.sub(r'[/\\:*?"<>|]', '_', bot.name)

    if format.lower() == "html":
        # 生成高保真、独立可离线查看的 HTML 排障报告
        body_spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")

        class _BodyWriter:
            def append(self, value: str) -> None:
                body_spool.write(value.encode("utf-8"))

        turns_html = _BodyWriter()
        for idx, msg in enumerate(history, 1):
            role = msg.get("role", "user")
            content = (msg.get("content") or "").strip()
            meta = msg.get("metadata", {}) or {}
            ts = msg.get("timestamp", "")

            if role == "user":
                atts_html = ""
                atts = meta.get("attachments", []) or []
                if atts:
                    items = "".join([
                        f"<li style='margin: 4px 0;'><span style='color: #0284c7;'>📎</span> <code>{html_lib.escape(str(a.get('name', '')))}</code> ({html_lib.escape(str(a.get('type', '')))}, {html_lib.escape(str(a.get('size_formatted', '')))})</li>"
                        for a in atts if isinstance(a, dict)
                    ])
                    atts_html = f"<div style='margin-top: 10px; font-size: 12px; color: #64748b;'><strong>附件:</strong><ul style='padding-left: 20px; margin: 4px 0;'>{items}</ul></div>"

                turns_html.append(f"""
                <div style="margin-bottom: 24px; padding: 18px 22px; border-radius: 12px; background: #f8fafc; border: 1px solid #e2e8f0;">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">
                        <span style="font-weight: 700; color: #0f172a; font-size: 14px;">👤 用户需求 [#{idx}]</span>
                        <span style="font-size: 11px; color: #94a3b8; font-family: monospace;">{html_lib.escape(str(ts))}</span>
                    </div>
                    <div class="markdown-content" style="font-size: 14px; line-height: 1.6; color: #334155; white-space: pre-wrap;">{html_lib.escape(content)}</div>
                    {atts_html}
                </div>
                """)
            else:
                thought = meta.get("thought", "") or ""
                thought_section = ""
                if thought:
                    thought_section = f"""
                    <details style="margin-bottom: 14px; background: #f1f5f9; padding: 10px 14px; border-radius: 8px; font-size: 12px; color: #475569; border-left: 3px solid #0284c7;">
                        <summary style="cursor: pointer; font-weight: 600; color: #0369a1;">💭 推理思考过程 (Thinking)</summary>
                        <div style="margin-top: 8px; white-space: pre-wrap; font-family: monospace; line-height: 1.5; font-size: 11px;">{html_lib.escape(str(thought))}</div>
                    </details>
                    """

                code_blocks = meta.get("code_blocks", []) or []
                logs = meta.get("execution_logs", []) or []
                code_section = ""
                if code_blocks:
                    c_parts = []
                    for cb in code_blocks:
                        if not isinstance(cb, dict):
                            continue
                        step_num = cb.get("step", 1)
                        c_code = cb.get("code", "") or ""
                        matching_log = next((l for l in logs if isinstance(l, dict) and l.get("step") == step_num), None)
                        log_out = matching_log.get("output", "") if matching_log else ""
                        c_parts.append(f"""
                        <div style="margin-top: 10px; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                            <div style="background: #0f172a; color: #94a3b8; font-size: 11px; font-family: monospace; padding: 6px 12px; display: flex; justify-content: space-between;">
                                <span>⚡ 沙箱 Python 执行 · 步骤 {step_num}</span>
                            </div>
                            <pre style="margin: 0; padding: 12px; background: #1e293b; color: #f8fafc; font-size: 12px; overflow-x: auto; font-family: monospace; line-height: 1.4;">{html_lib.escape(str(c_code))}</pre>
                            {f'<div style="background: #f8fafc; padding: 10px 12px; font-size: 11px; border-top: 1px solid #e2e8f0; font-family: monospace; color: #334155;"><strong style="color: #0284c7;">执行结果:</strong><div style="white-space: pre-wrap; margin-top: 4px;">{html_lib.escape(str(log_out))}</div></div>' if log_out else ''}
                        </div>
                        """)
                    code_section = "".join(c_parts)

                turns_html.append(f"""
                <div style="margin-bottom: 28px; padding: 20px 24px; border-radius: 12px; background: #ffffff; border: 1px solid #cbd5e1; box-shadow: 0 1px 4px rgba(0,0,0,0.05);">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid #f1f5f9;">
                        <span style="font-weight: 700; color: #0284c7; font-size: 14px;">🤖 {html_lib.escape(bot.name)} 反馈 [#{idx}]</span>
                        <span style="font-size: 11px; color: #94a3b8; font-family: monospace;">{html_lib.escape(str(ts))}</span>
                    </div>
                    {thought_section}
                    {code_section}
                    <div class="markdown-content" style="margin-top: 14px; font-size: 14px; line-height: 1.7; color: #1e293b; white-space: pre-wrap;">{html_lib.escape(content)}</div>
                </div>
                """)

        # Keep the document shell small and stream the potentially large body
        # from the spool in bounded chunks.
        body_content = "<!-- TIM_BODY_STREAM_MARKER -->"
        html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-hashes' 'sha256-MguIPR6qNR8D3B+eAlK+bIRTZe8t3wkOY4B/56Me9FU='; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'">
    <title>TC Studio 智能体排障分析报告 - {html_lib.escape(bot.name)}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: #f1f5f9;
            color: #0f172a;
            margin: 0;
            padding: 30px 20px;
        }}
        .container {{
            max-width: 920px;
            margin: 0 auto;
            background: #ffffff;
            border-radius: 16px;
            padding: 32px 36px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.06);
            border: 1px solid #e2e8f0;
        }}
        .header-actions {{
            display: flex;
            gap: 8px;
            margin-top: 14px;
        }}
        .btn {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 14px;
            border-radius: 8px;
            font-size: 12px;
            font-weight: 600;
            text-decoration: none;
            cursor: pointer;
            border: 1px solid #cbd5e1;
            background: #ffffff;
            color: #334155;
            transition: all 0.15s ease;
        }}
        .btn:hover {{
            background: #f8fafc;
            border-color: #94a3b8;
            color: #0f172a;
        }}
        .btn-primary {{
            background: #0284c7;
            color: #ffffff;
            border-color: #0284c7;
        }}
        .btn-primary:hover {{
            background: #0369a1;
            border-color: #0369a1;
        }}
        .markdown-rendered h1, .markdown-rendered h2, .markdown-rendered h3 {{
            margin-top: 18px;
            margin-bottom: 8px;
            font-weight: 700;
            color: #0f172a;
        }}
        .markdown-rendered h1 {{ font-size: 18px; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; }}
        .markdown-rendered h2 {{ font-size: 16px; border-bottom: 1px solid #f1f5f9; padding-bottom: 4px; }}
        .markdown-rendered h3 {{ font-size: 14px; }}
        .markdown-rendered p {{ margin: 8px 0; line-height: 1.6; }}
        .markdown-rendered table {{
            border-collapse: collapse;
            width: 100%;
            margin: 12px 0;
            font-size: 12px;
        }}
        .markdown-rendered th, .markdown-rendered td {{
            border: 1px solid #cbd5e1;
            padding: 8px 12px;
            text-align: left;
        }}
        .markdown-rendered th {{
            background: #f8fafc;
            font-weight: 600;
            color: #334155;
        }}
        .markdown-rendered blockquote {{
            margin: 12px 0;
            padding: 8px 16px;
            border-left: 4px solid #0284c7;
            background: #f0f9ff;
            color: #0369a1;
            border-radius: 0 8px 8px 0;
        }}
        .markdown-rendered code {{
            background: #f1f5f9;
            padding: 2px 6px;
            border-radius: 4px;
            font-family: monospace;
            font-size: 12px;
            color: #0f172a;
        }}
        .markdown-rendered ul, .markdown-rendered ol {{
            padding-left: 20px;
            margin: 8px 0;
        }}
        .markdown-rendered li {{
            margin: 4px 0;
        }}
        @media print {{
            body {{ background: #fff; padding: 0; }}
            .container {{ box-shadow: none; border: none; padding: 0; max-width: 100%; }}
            .header-actions {{ display: none !important; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <header style="margin-bottom: 28px; padding-bottom: 20px; border-bottom: 2px solid #0284c7;">
            <div style="display: flex; align-items: center; justify-content: space-between;">
                <div style="display: flex; align-items: center; gap: 12px;">
                    <span style="font-size: 32px;">{html_lib.escape(bot.avatar or '🤖')}</span>
                    <div>
                        <h1 style="margin: 0; font-size: 20px; font-weight: 800; color: #0f172a;">TC Studio 智能体排障分析报告</h1>
                        <p style="margin: 4px 0 0; font-size: 13px; color: #64748b;">
                            BOT: <strong>{html_lib.escape(bot.name)}</strong> ({html_lib.escape(bot.id)})
                        </p>
                    </div>
                </div>
                <div style="text-align: right; font-size: 11px; color: #94a3b8; font-family: monospace;">
                    <div>生成时间: {html_lib.escape(export_time)}</div>
                    <div>会话记录: {len(history)} 条</div>
                </div>
            </div>
            <div style="margin-top: 14px; font-size: 12px; color: #475569; background: #f8fafc; padding: 10px 14px; border-radius: 8px; border: 1px solid #e2e8f0;">
                <strong>人设与定位:</strong> {html_lib.escape(bot.description or (bot.base_prompt or '')[:140])}
            </div>
            <div class="header-actions">
                <button type="button" onclick="window.print()" class="btn btn-primary">
                    🖨️ 打印报告 / 另存为 PDF
                </button>
                <a href="?format=markdown" class="btn">
                    📥 下载为 Markdown (.md)
                </a>
            </div>
        </header>

        <main>
            {body_content}
        </main>

        <footer style="margin-top: 36px; padding-top: 16px; border-top: 1px solid #e2e8f0; text-align: center; font-size: 11px; color: #94a3b8;">
            本报告由 Tencent Cloud TIM Studio 智能体全流程自动化生成 · 包含全链路代码执行与沙箱结果记录
        </footer>
    </div>

    <!-- 会话内容保持 HTML 转义后的纯文本，避免在导出报告中重新激活不可信 Markdown。 -->
</body>
</html>"""

        html_prefix, html_suffix = html_doc.split(body_content, 1)
        html_prefix_bytes = html_prefix.encode("utf-8")
        html_suffix_bytes = html_suffix.encode("utf-8")
        if len(html_prefix_bytes) + body_spool.tell() + len(html_suffix_bytes) > MAX_AGENT_EXPORT_BYTES:
            body_spool.close()
            raise HTTPException(status_code=413, detail="会话导出内容超过 100 MiB 安全上限")

        body_spool.seek(0)

        ascii_name = f"tim_report_{bot_id}_{int(time.time())}.html"
        encoded_name = urllib.parse.quote(f"{clean_bot_name}_排障报告_{time.strftime('%Y%m%d_%H%M%S')}.html")
        disposition_type = "inline" if preview else "attachment"

        def html_stream():
            try:
                yield html_prefix_bytes
                while True:
                    chunk = body_spool.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
                yield html_suffix_bytes
            finally:
                body_spool.close()

        return StreamingResponse(
            html_stream(),
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'{disposition_type}; filename="{ascii_name}"; filename*=utf-8\'\'{encoded_name}',
                # Permit only the fixed print handler; report content remains
                # escaped and no arbitrary script source is allowed.
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-hashes' 'sha256-MguIPR6qNR8D3B+eAlK+bIRTZe8t3wkOY4B/56Me9FU='; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            }
        )

    # 默认 Markdown 格式导出
    md_spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")

    class _MarkdownLines:
        def __init__(self, spool):
            self.spool = spool
            self.first = True

        def append(self, value: str) -> None:
            if not self.first:
                self.spool.write(b"\n")
            self.spool.write(str(value).encode("utf-8"))
            self.first = False

    lines = _MarkdownLines(md_spool)
    for initial_line in [
        f"# 📋 TC Studio 智能体排障分析报告 - {bot.name}",
        "",
        f"> **生成时间**: {export_time}  ",
        f"> **BOT**: {bot.avatar} **{bot.name}** (`{bot.id}`)  ",
        f"> **职责定位**: {bot.description or '腾讯云 IM 全能业务技术支持'}  ",
        f"> **累计会话**: 共计 {len(history)} 条排障与操作记录  ",
        "",
        "---",
        ""
    ]:
        lines.append(initial_line)

    for idx, msg in enumerate(history, 1):
        role = msg.get("role", "user")
        content = (msg.get("content") or "").strip()
        meta = msg.get("metadata", {}) or {}
        ts = msg.get("timestamp", "")

        if role == "user":
            lines.append(f"### 👤 用户需求 [#{idx}] ({ts})\n")
            lines.append(f"{content}\n")
            atts = meta.get("attachments", []) or []
            if atts:
                lines.append("**📎 上传附件列表:**")
                for a in atts:
                    if isinstance(a, dict):
                        lines.append(f"- `{a.get('name')}` ({a.get('type')}, 大小: {a.get('size_formatted', '')})")
                lines.append("")
        else:
            lines.append(f"### 🤖 智能体回复 [#{idx}] ({ts})\n")
            thought = meta.get("thought", "") or ""
            if thought:
                lines.append("<details>\n<summary>💭 展开查看思考链推理过程</summary>\n")
                lines.append(thought)
                lines.append("\n</details>\n")

            code_blocks = meta.get("code_blocks", []) or []
            logs = meta.get("execution_logs", []) or []
            if code_blocks:
                lines.append("#### ⚙️ 沙箱 Python 代码执行与日志\n")
                for cb in code_blocks:
                    if isinstance(cb, dict):
                        step_num = cb.get("step", 1)
                        c_code = cb.get("code", "")
                        lines.append(f"```python\n# 步骤 {step_num}\n{c_code}\n```\n")
                        matching_log = next((l for l in logs if isinstance(l, dict) and l.get("step") == step_num), None)
                        if matching_log:
                            lines.append(f"**执行结果 (步骤 {step_num}):**\n\n{matching_log.get('output', '')}\n")

            lines.append(f"#### 🎯 智能体结论\n\n{content}\n")
            lines.append("\n---\n")

    if md_spool.tell() > MAX_AGENT_EXPORT_BYTES:
        md_spool.close()
        raise HTTPException(status_code=413, detail="会话导出内容超过 100 MiB 安全上限")
    md_spool.seek(0)
    ascii_name = f"tim_report_{bot_id}_{int(time.time())}.md"
    encoded_name = urllib.parse.quote(f"{clean_bot_name}_排障报告_{time.strftime('%Y%m%d_%H%M%S')}.md")
    def markdown_stream():
        try:
            while True:
                chunk = md_spool.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            md_spool.close()

    return StreamingResponse(
        markdown_stream(),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=utf-8\'\'{encoded_name}'
        }
    )


@router.get("/topology", dependencies=[Depends(require_admin)])
def get_orchestration_topology():
    """获取系统全局多智能体协同网络拓扑（节点、流转链路、调用频次与近期协同事件）"""
    topology = agent_dependencies.bot_manager.get_orchestration_topology()
    return topology


@router.get("/bots/{bot_id}/orchestrations", dependencies=[Depends(require_bot_access)])
def get_bot_orchestrations(bot_id: str, limit: int = Query(default=20, ge=1, le=100), user: CurrentUser = Depends(current_user)):
    """获取当前用户的协同流水；管理员全范围观测使用单独的 topology 入口。"""
    all_events = agent_dependencies.bot_manager.get_orchestrations(limit=200, user_id=user.subject, is_admin=False)
    related = [e for e in all_events if e.get("caller_bot_id") == bot_id or e.get("target_bot_id") == bot_id]
    return {"orchestrations": related[:limit]}


router.include_router(bot_router)
router.include_router(chat_router)
router.include_router(runtime_router)
router.include_router(lifecycle_router)
router.include_router(knowledge_router)
router.include_router(files_router)
