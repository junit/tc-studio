"""Knowledge-base lifecycle routes for agent bots."""

from __future__ import annotations

import os
import sys

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import agent as agent_api

router = APIRouter()


@router.get(
    "/bots/{bot_id}/knowledge/docs",
    dependencies=[Depends(agent_api.require_bot_access)],
)
def list_bot_knowledge_docs(bot_id: str):
    """获取指定智能体挂载的所有企业知识库与手册文档"""
    bot = agent_api.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"docs": agent_api.rag_manager.list_documents(bot_id)}


@router.post(
    "/bots/{bot_id}/knowledge/upload",
    dependencies=[Depends(agent_api.require_bot_access)],
)
async def upload_bot_knowledge_doc(
    bot_id: str,
    file: UploadFile = File(...),
):
    """上传并挂载业务规范文档或排障手册。"""
    bot = agent_api.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    filename = file.filename or "unknown_doc.txt"
    extension = os.path.splitext(filename)[1].lower()
    if extension == ".xls":
        raise HTTPException(
            status_code=422,
            detail="不支持旧版 .xls 格式，请另存为 .xlsx 后重新上传",
        )
    if extension == ".xlsx":
        raise HTTPException(
            status_code=422,
            detail="知识库暂不支持 Excel 文件，请转换为 CSV 或 PDF 后上传",
        )
    content = await file.read(agent_api.MAX_KNOWLEDGE_UPLOAD_BYTES + 1)
    if len(content) > agent_api.MAX_KNOWLEDGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件内容为空")

    try:
        doc_meta = await run_in_threadpool(
            agent_api.rag_manager.add_document,
            bot_id,
            filename,
            content,
        )
    except Exception as exc:
        agent_api.logger.warning(
            "Knowledge document indexing failed for bot %s: %s",
            bot_id,
            exc,
        )
        raise HTTPException(
            status_code=422,
            detail=f"知识库文档无法建立索引: {exc}",
        ) from exc
    return {
        "success": True,
        "message": (
            f"文档《{filename}》已成功挂载并构建 RAG 索引"
            f"（生成 {doc_meta.get('chunks_count')} 个检索切片）"
        ),
        "doc": doc_meta,
    }


@router.put(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(agent_api.require_bot_access)],
)
def update_bot_knowledge_doc(
    bot_id: str,
    doc_id: str,
    payload: agent_api.ToggleKnowledgePayload,
):
    """启用或禁用某篇文档参与 RAG 语义检索"""
    updated = agent_api.rag_manager.toggle_document(
        bot_id,
        doc_id,
        payload.enabled,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.delete(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(agent_api.require_bot_access)],
)
def delete_bot_knowledge_doc(bot_id: str, doc_id: str):
    """删除挂载的知识文档及其索引切片"""
    removed = agent_api.rag_manager.delete_document(bot_id, doc_id)
    if not removed:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/knowledge/search",
    dependencies=[Depends(agent_api.require_bot_access)],
)
def test_search_bot_knowledge(
    bot_id: str,
    payload: agent_api.SearchKnowledgePayload,
):
    """在线检索与召回调试。"""
    results = agent_api.rag_manager.search(
        bot_id=bot_id,
        query=payload.query,
        top_k=payload.top_k or 4,
        min_score=payload.min_score or 0.05,
    )
    return {
        "query": payload.query,
        "count": len(results),
        "results": results,
    }


@router.get(
    "/bots/{bot_id}/knowledge/docs/{doc_id}/download",
    dependencies=[Depends(agent_api.require_bot_access)],
)
def download_knowledge_doc(bot_id: str, doc_id: str):
    """下载知识库原始文件"""
    path = agent_api.rag_manager.get_document_file_path(bot_id, doc_id)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="文件不存在")
    doc = agent_api.rag_manager.get_document(bot_id, doc_id)
    filename = doc.get("name") if doc else os.path.basename(path)
    return FileResponse(
        path=path,
        filename=filename,
        media_type="application/octet-stream",
    )


_EXPORTED_ROUTE_NAMES = (
    "delete_bot_knowledge_doc",
    "download_knowledge_doc",
    "list_bot_knowledge_docs",
    "test_search_bot_knowledge",
    "update_bot_knowledge_doc",
    "upload_bot_knowledge_doc",
)

for _route_name in _EXPORTED_ROUTE_NAMES:
    setattr(agent_api, _route_name, globals()[_route_name])

if not getattr(agent_api, "_REGISTERING_AGENT_SUBROUTERS", False):
    agent_api.router.include_router(router)
    lifecycle_module = sys.modules.get(f"{__package__}.agent_lifecycle")
    if lifecycle_module is not None:
        agent_api.router.include_router(lifecycle_module.router)
