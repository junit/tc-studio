"""Knowledge-base lifecycle routes for agent bots."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import agent_dependencies
from .agent_dependencies import require_bot_access
from .agent_schemas import (
    BatchDeleteKnowledgePayload,
    SearchKnowledgePayload,
    ToggleKnowledgePayload,
)

router = APIRouter()

MAX_KNOWLEDGE_UPLOAD_BYTES = 20 * 1024 * 1024


@router.get(
    "/bots/{bot_id}/knowledge/docs",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_knowledge_docs(bot_id: str):
    """获取指定智能体挂载的所有企业知识库与手册文档"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"docs": agent_dependencies.rag_manager.list_documents(bot_id)}


@router.post(
    "/bots/{bot_id}/knowledge/upload",
    dependencies=[Depends(require_bot_access)],
)
async def upload_bot_knowledge_doc(
    bot_id: str,
    file: UploadFile = File(...),
    async_index: bool | None = Query(default=None, description="是否启用后台异步切片建索引"),
):
    """上传并挂载业务规范文档或排障手册。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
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
    content = await file.read(MAX_KNOWLEDGE_UPLOAD_BYTES + 1)
    if len(content) > MAX_KNOWLEDGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件内容为空")

    use_async = agent_dependencies.rag_manager.should_async_index(
        filename, len(content), async_index
    )
    if use_async:
        try:
            doc_meta = await run_in_threadpool(
                agent_dependencies.rag_manager.enqueue_document,
                bot_id,
                filename,
                content,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "success": True,
            "async_indexing": True,
            "message": f"文档《{filename}》已上传，正在后台切片建索引",
            "doc": doc_meta,
        }

    try:
        doc_meta = await run_in_threadpool(
            agent_dependencies.rag_manager.add_document,
            bot_id,
            filename,
            content,
        )
    except Exception as exc:
        agent_dependencies.logger.warning(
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
        "async_indexing": False,
        "message": (
            f"文档《{filename}》已成功挂载并构建 RAG 索引"
            f"（生成 {doc_meta.get('chunks_count')} 个检索切片）"
        ),
        "doc": doc_meta,
    }


@router.put(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(require_bot_access)],
)
def update_bot_knowledge_doc(
    bot_id: str,
    doc_id: str,
    payload: ToggleKnowledgePayload,
):
    """启用或禁用某篇文档参与 RAG 语义检索"""
    try:
        updated = agent_dependencies.rag_manager.toggle_document(
            bot_id,
            doc_id,
            payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/knowledge/docs/{doc_id}/retry",
    dependencies=[Depends(require_bot_access)],
)
def retry_bot_knowledge_doc(bot_id: str, doc_id: str):
    """重试失败或中断的知识库文档后台索引任务"""
    try:
        doc_meta = agent_dependencies.rag_manager.retry_document(bot_id, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc_meta is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc_meta}


@router.post(
    "/bots/{bot_id}/knowledge/docs/batch-delete",
    dependencies=[Depends(require_bot_access)],
)
def batch_delete_bot_knowledge_docs(
    bot_id: str,
    payload: BatchDeleteKnowledgePayload,
):
    """批量删除挂载的知识文档及其索引切片"""
    result = agent_dependencies.rag_manager.delete_documents_batch(bot_id, payload.doc_ids)
    return {"success": True, **result}


@router.delete(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_knowledge_doc(bot_id: str, doc_id: str):
    """删除挂载的知识文档及其索引切片"""
    removed = agent_dependencies.rag_manager.delete_document(bot_id, doc_id)
    if not removed:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/knowledge/search",
    dependencies=[Depends(require_bot_access)],
)
def test_search_bot_knowledge(
    bot_id: str,
    payload: SearchKnowledgePayload,
):
    """在线检索与召回调试。"""
    results = agent_dependencies.rag_manager.search(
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
    dependencies=[Depends(require_bot_access)],
)
def download_knowledge_doc(bot_id: str, doc_id: str):
    """下载知识库原始文件"""
    path = agent_dependencies.rag_manager.get_document_file_path(bot_id, doc_id)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="文件不存在")
    doc = agent_dependencies.rag_manager.get_document(bot_id, doc_id)
    filename = doc.get("name") if doc else os.path.basename(path)
    return FileResponse(
        path=path,
        filename=filename,
        media_type="application/octet-stream",
    )
