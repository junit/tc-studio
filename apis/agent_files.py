"""File workspace routes for agent bots."""

# ruff: noqa

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import re
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from contextlib import suppress

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from core.agent.file_parser import parse_file_summary
from core.auth import CurrentUser, current_user

from . import agent_dependencies
from .agent_dependencies import require_bot_access
from .agent_schemas import BatchDeleteFilesPayload
from .agent_svg import (
    MAX_SAFE_SVG_BYTES,
    sanitize_svg,
)

router = APIRouter()

MAX_AGENT_UPLOAD_BYTES = 50 * 1024 * 1024
# Bound both the number and aggregate size of files an export can materialize
# in memory.  The per-file upload limit alone does not bound generated files
# or a long-lived bot's total export size.
MAX_AGENT_FILES_PER_BOT = 1000
MAX_AGENT_EXPORT_BYTES = 100 * 1024 * 1024


@router.post("/bots/{bot_id}/files/cleanup", dependencies=[Depends(require_bot_access)])
def cleanup_bot_files(bot_id: str, user: CurrentUser = Depends(current_user)):
    """主动扫描并清理未在历史消息中引用的孤儿文件"""
    try:
        deleted = agent_dependencies.bot_manager.cleanup_unreferenced_files(
            bot_id,
            user_id=user.subject,
        )
    except Exception as exc:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.cleanup",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={"error_type": type(exc).__name__},
        )
        raise
    agent_dependencies._write_agent_audit(
        user,
        action="agent.file.cleanup",
        bot_id=bot_id,
        metadata={"deleted_count": int(deleted)},
    )
    return {"success": True, "cleaned_count": deleted}


@router.post("/bots/{bot_id}/upload", dependencies=[Depends(require_bot_access)])
async def upload_bot_file(
    bot_id: str,
    file: UploadFile = File(...),
    user: CurrentUser = Depends(current_user),
):
    """
    上传文件/文档/图片附件给智能体处理
    支持 DOCX, XLSX/XLS, CSV, TXT, JSON, MD, LOG, PDF, 以及各类图片
    自动提取结构化数据摘要供大模型理解
    """
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    bot_dir = agent_dependencies.bot_manager._runtime_dir(bot_id)
    uploads_dir = os.path.join(bot_dir, "uploads")
    try:
        os.makedirs(uploads_dir, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法创建文件上传目录") from exc
    original_filename = file.filename or "uploaded_file"
    safe_name = os.path.basename(original_filename)
    safe_name = re.sub(r"[^\w\.\-\u4e00-\u9fa5]", "_", safe_name)
    # Millisecond timestamps collide across two API processes.  The opaque
    # suffix keeps both the stored filename and the SQLite primary key unique
    # during concurrent single-host uploads.
    file_id = f"f_{int(time.time() * 1000)}_{uuid.uuid4().hex[:12]}"
    saved_name = f"{file_id}_{safe_name}"
    saved_path = os.path.abspath(os.path.join(uploads_dir, saved_name))

    content = await file.read(MAX_AGENT_UPLOAD_BYTES + 1)
    if len(content) > MAX_AGENT_UPLOAD_BYTES:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="REJECTED",
            metadata={
                "file_id": file_id,
                "size_bytes": len(content),
                "reason": "size_limit",
            },
        )
        raise HTTPException(status_code=413, detail="上传文件超过 50 MiB 限制")

    bot_scope = agent_dependencies.bot_manager._metadata_scope(
        bot_id,
        user_id=user.subject,
        bot=bot,
    )
    reserved = agent_dependencies.bot_manager.metadata_store.reserve_file_slot(
        reservation_id=file_id,
        bot_id=bot_id,
        max_files=MAX_AGENT_FILES_PER_BOT,
        **bot_scope,
    )
    if not reserved:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="REJECTED",
            metadata={"file_id": file_id, "reason": "file_count_limit"},
        )
        raise HTTPException(
            status_code=413,
            detail="该智能体文件数量已达到上限，请先清理旧文件",
        )

    try:
        with open(saved_path, "wb") as output:
            output.write(content)
    except OSError as exc:
        agent_dependencies.bot_manager.metadata_store.release_file_slot(
            file_id,
            **bot_scope,
        )
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={
                "file_id": file_id,
                "reason": "file_write",
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(status_code=500, detail="文件保存失败") from exc

    try:
        parsed = await run_in_threadpool(
            parse_file_summary,
            saved_path,
            safe_name,
        )
    except Exception as exc:
        with suppress(OSError):
            os.remove(saved_path)
        agent_dependencies.bot_manager.metadata_store.release_file_slot(
            file_id,
            **bot_scope,
        )
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={
                "file_id": file_id,
                "reason": "parse",
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(status_code=422, detail="文件解析失败") from exc
    if parsed.get("error") == "pdf_page_limit":
        with suppress(OSError):
            os.remove(saved_path)
        agent_dependencies.bot_manager.metadata_store.release_file_slot(
            file_id,
            **bot_scope,
        )
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="REJECTED",
            metadata={"file_id": file_id, "reason": "pdf_page_limit"},
        )
        raise HTTPException(
            status_code=422,
            detail=parsed.get("error_detail", "PDF 页数超过安全上限"),
        )
    try:
        content_sha256 = hashlib.sha256(content).hexdigest()
        agent_dependencies.bot_manager.register_bot_file(
            bot_id,
            file_id=file_id,
            original_name=safe_name,
            stored_name=saved_name,
            content_type=file.content_type,
            size_bytes=len(content),
            sha256=content_sha256,
            user_id=user.subject,
        )
    except Exception as exc:
        with suppress(OSError):
            os.remove(saved_path)
        agent_dependencies.bot_manager.metadata_store.release_file_slot(
            file_id,
            **bot_scope,
        )
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.upload",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={
                "file_id": file_id,
                "reason": "metadata",
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(status_code=500, detail="文件元数据写入失败") from exc
    agent_dependencies._write_agent_audit(
        user,
        action="agent.file.upload",
        bot_id=bot_id,
        metadata={
            "file_id": file_id,
            "size_bytes": len(content),
            "sha256": content_sha256,
            "original_name": safe_name,
        },
    )
    file_url = f"/api/agent/bots/{bot_id}/files/{saved_name}"

    data_url = None
    if parsed["category"] == "image" and len(content) <= 3 * 1024 * 1024:
        mime = file.content_type or f"image/{parsed['type']}"
        b64 = base64.b64encode(content).decode("utf-8")
        data_url = f"data:{mime};base64,{b64}"

    return {
        "success": True,
        "file": {
            "id": file_id,
            "name": safe_name,
            "saved_name": saved_name,
            "size": len(content),
            "size_formatted": parsed["size_formatted"],
            "type": parsed["type"],
            "category": parsed["category"],
            "path": saved_path,
            "url": file_url,
            "data_url": data_url,
            "summary": parsed["summary"],
            "preview": parsed["preview"],
            "meta": parsed.get("meta", {}),
        },
    }


@router.get(
    "/bots/{bot_id}/files/{filename}",
    dependencies=[Depends(require_bot_access)],
)
@router.head(
    "/bots/{bot_id}/files/{filename}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_file(
    bot_id: str,
    filename: str,
    download: bool = Query(default=False),
):
    """在线预览或下载智能体已上传的文件或生成的文件。"""
    bot_dir = agent_dependencies.bot_manager._runtime_dir(bot_id)
    uploads_dir = os.path.join(bot_dir, "uploads")
    safe_filename = os.path.basename(filename)
    uploads_root = os.path.realpath(uploads_dir)

    def confined_file_path(name: str) -> str | None:
        """Resolve an upload member without allowing traversal or symlinks out."""
        candidate = os.path.realpath(
            os.path.join(uploads_root, os.path.basename(str(name))),
        )
        try:
            if os.path.commonpath([uploads_root, candidate]) != uploads_root:
                return None
        except ValueError:
            return None
        return candidate if os.path.isfile(candidate) else None

    file_path = None
    bot_metadata = agent_dependencies.bot_manager.get_bot(bot_id)
    file_scope = agent_dependencies.bot_manager._metadata_scope(
        bot_id,
        bot=bot_metadata,
    )
    metadata_record = agent_dependencies.bot_manager.metadata_store.find_file(
        bot_id,
        safe_filename,
        **file_scope,
    )
    if metadata_record:
        stored_member = os.path.basename(str(metadata_record["stored_name"]))
        file_path = confined_file_path(stored_member)
        if file_path is None:
            raw_candidate = os.path.join(uploads_root, stored_member)
            blob_store = agent_dependencies.bot_manager._shared_blob_store()
            if (
                not os.path.lexists(raw_candidate)
                and os.path.commonpath([uploads_root, os.path.abspath(raw_candidate)]) == uploads_root
                and blob_store.enabled
                and metadata_record.get("blob_uri")
            ):
                blob_store.hydrate_to_path(
                    str(metadata_record["blob_uri"]),
                    raw_candidate,
                    expected_sha256=str(metadata_record.get("sha256") or ""),
                )
                file_path = confined_file_path(stored_member)
        if file_path is None:
            raise HTTPException(status_code=404, detail="文件不存在或完整性校验失败")
        try:
            if int(metadata_record.get("size_bytes") or 0) != os.path.getsize(file_path):
                raise HTTPException(status_code=404, detail="文件不存在或完整性校验失败")
            expected_sha256 = str(metadata_record.get("sha256") or "")
            if expected_sha256:
                digest = hashlib.sha256()
                with open(file_path, "rb") as verified_file:
                    for chunk in iter(lambda: verified_file.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != expected_sha256:
                    raise HTTPException(status_code=404, detail="文件不存在或完整性校验失败")
        except OSError as exc:
            raise HTTPException(status_code=404, detail="文件不存在或完整性校验失败") from exc
    else:
        raise HTTPException(status_code=404, detail="文件不存在或尚未登记")

    mime_type, _ = mimetypes.guess_type(file_path)
    active_mime = mime_type in {
        "text/html",
        "application/xhtml+xml",
        "application/javascript",
    }
    is_previewable = bool(
        mime_type
        and (
            mime_type.startswith("image/")
            or mime_type
            in ("application/pdf", "text/plain", "text/markdown", "application/json")
        )
    )
    if mime_type == "image/svg+xml":
        try:
            with open(file_path, "rb") as svg_file:
                svg_content = svg_file.read(MAX_SAFE_SVG_BYTES + 1)
            sanitized_svg = sanitize_svg(svg_content)
        except (OSError, ValueError):
            disposition = "attachment"
            media_type = "application/octet-stream"
        else:
            disposition = "attachment" if download else "inline"
            safe_ascii_name = (
                re.sub(r"[^A-Za-z0-9._-]", "_", safe_filename) or "image.svg"
            )
            encoded_name = urllib.parse.quote(safe_filename, safe="")
            return Response(
                content=sanitized_svg,
                media_type="image/svg+xml",
                headers={
                    "Content-Disposition": (
                        f'{disposition}; filename="{safe_ascii_name}"; '
                        f"filename*=UTF-8''{encoded_name}"
                    ),
                    "Content-Security-Policy": (
                        "default-src 'none'; script-src 'none'; object-src 'none'; "
                        "img-src data:; base-uri 'none'; frame-ancestors 'none'"
                    ),
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )
    else:
        disposition = (
            "attachment"
            if download or active_mime
            else ("inline" if is_previewable else "attachment")
        )
        media_type = (
            "application/octet-stream"
            if active_mime
            else (mime_type or "application/octet-stream")
        )

    response = FileResponse(
        file_path,
        media_type=media_type,
        content_disposition_type=disposition,
        filename=(
            str(metadata_record["original_name"])
            if metadata_record
            else safe_filename
        ),
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/bots/{bot_id}/files", dependencies=[Depends(require_bot_access)])
def list_bot_files(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """产出物与文件管理中心：获取智能体所有上传与生成的文件清单"""
    return {
        "files": agent_dependencies.bot_manager.list_bot_files(
            bot_id,
            user_id=user.subject,
        )
    }


@router.delete(
    "/bots/{bot_id}/files/{filename}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_file(
    bot_id: str,
    filename: str,
    user: CurrentUser = Depends(current_user),
):
    """删除智能体文件中心里的单个文件"""
    try:
        ok = agent_dependencies.bot_manager.delete_bot_file(
            bot_id,
            filename,
            user_id=user.subject,
        )
    except Exception as exc:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.delete",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={
                "filename": os.path.basename(filename),
                "error_type": type(exc).__name__,
            },
        )
        raise
    if not ok:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.delete",
            bot_id=bot_id,
            outcome="REJECTED",
            metadata={
                "filename": os.path.basename(filename),
                "reason": "not_found",
            },
        )
        raise HTTPException(status_code=404, detail="文件不存在或删除失败")
    agent_dependencies._write_agent_audit(
        user,
        action="agent.file.delete",
        bot_id=bot_id,
        metadata={"filename": os.path.basename(filename)},
    )
    return {"success": True}


@router.post(
    "/bots/{bot_id}/files/batch-delete",
    dependencies=[Depends(require_bot_access)],
)
def batch_delete_bot_files(
    bot_id: str,
    payload: BatchDeleteFilesPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量删除智能体文件中心里的多个文件"""
    requested = list(dict.fromkeys(str(item).strip() for item in payload.filenames if str(item).strip()))
    deleted_names: list[str] = []
    not_found_names: list[str] = []
    for name in requested:
        ok = agent_dependencies.bot_manager.delete_bot_file(
            bot_id,
            name,
            user_id=user.subject,
        )
        if ok:
            deleted_names.append(name)
        else:
            not_found_names.append(name)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.file.batch_delete",
        bot_id=bot_id,
        metadata={
            "requested_count": len(requested),
            "deleted_count": len(deleted_names),
        },
    )
    return {
        "success": True,
        "deleted_names": deleted_names,
        "deleted_count": len(deleted_names),
        "not_found_names": not_found_names,
    }


def _unique_archive_name(clean_name: str, used_names: set[str]) -> str:
    base, ext = os.path.splitext(clean_name)
    archive_name = clean_name
    suffix = 1
    while archive_name in used_names:
        archive_name = f"{base} ({suffix}){ext}"
        suffix += 1
    used_names.add(archive_name)
    return archive_name


@router.get("/bots/{bot_id}/files-export", dependencies=[Depends(require_bot_access)])
def export_all_bot_files(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """一键打包下载智能体所有产出物与文件。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    bot_dir = agent_dependencies.bot_manager._runtime_dir(bot_id, user.subject)
    uploads_dir = os.path.join(bot_dir, "uploads")
    scope = agent_dependencies.bot_manager._metadata_scope(
        bot_id,
        user_id=user.subject,
        bot=bot,
    )
    records = agent_dependencies.bot_manager.metadata_store.list_files(bot_id, **scope)
    if not records:
        raise HTTPException(status_code=404, detail="该智能体当前暂无任何产出物或文件")

    export_files: list[tuple[str, str, int]] = []
    total_bytes = 0
    blob_store = agent_dependencies.bot_manager._shared_blob_store()
    for record in sorted(records, key=lambda item: str(item["stored_name"])):
        fn = str(record["stored_name"])
        if (
            record is None
            or fn != os.path.basename(fn)
            or fn.startswith((".", "_"))
            or fn.lower().endswith((".tmp", ".bin"))
        ):
            continue
        if len(export_files) >= MAX_AGENT_FILES_PER_BOT:
            break
        file_path = os.path.join(uploads_dir, fn)
        if not os.path.lexists(file_path) and blob_store.enabled and record.get("blob_uri"):
            blob_store.hydrate_to_path(
                str(record["blob_uri"]),
                file_path,
                expected_sha256=str(record.get("sha256") or ""),
            )
        try:
            if os.path.islink(file_path) or not os.path.isfile(file_path):
                continue
            size = os.path.getsize(file_path)
            if size != int(record["size_bytes"] or 0):
                continue
            if record.get("sha256"):
                digest = hashlib.sha256()
                with open(file_path, "rb") as verified:
                    for chunk in iter(lambda: verified.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != record["sha256"]:
                    continue
        except OSError as exc:
            raise HTTPException(status_code=500, detail="读取待导出文件失败") from exc
        if total_bytes + size > MAX_AGENT_EXPORT_BYTES:
            break
        export_files.append((str(record["original_name"] or fn), file_path, size))
        total_bytes += size
    if not export_files:
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.export",
            bot_id=bot_id,
            outcome="REJECTED",
            metadata={"reason": "no_exportable_files"},
        )
        raise HTTPException(status_code=404, detail="该智能体当前暂无可导出的普通文件")

    tmp = tempfile.NamedTemporaryFile(
        prefix="tim_files_export_",
        suffix=".zip",
        delete=False,
    )
    tmp_path = tmp.name
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            used_names = set()
            for filename, file_path, _size in export_files:
                archive_name = _unique_archive_name(filename, used_names)
                archive.write(file_path, arcname=archive_name)
                if tmp.tell() > MAX_AGENT_EXPORT_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="导出文件压缩结果超过 100 MiB 安全上限",
                    )
        tmp.flush()
        if os.path.getsize(tmp_path) > MAX_AGENT_EXPORT_BYTES:
            raise HTTPException(
                status_code=413,
                detail="导出文件压缩结果超过 100 MiB 安全上限",
            )
    except Exception:
        with suppress(OSError):
            tmp.close()
        with suppress(OSError):
            os.remove(tmp_path)
        agent_dependencies._write_agent_audit(
            user,
            action="agent.file.export",
            bot_id=bot_id,
            outcome="FAILED",
            metadata={"reason": "archive_build"},
        )
        raise
    finally:
        with suppress(OSError):
            tmp.close()

    ascii_filename = f"{bot_id}_files_{int(time.time())}.zip"
    encoded_filename = urllib.parse.quote(
        f"{bot.name}_files_{int(time.time())}.zip",
    )

    def zip_stream():
        try:
            with open(tmp_path, "rb") as archive:
                while True:
                    chunk = archive.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            agent_dependencies._write_agent_audit(
                user,
                action="agent.file.export",
                bot_id=bot_id,
                metadata={
                    "file_count": len(export_files),
                    "size_bytes": total_bytes,
                },
            )
        except Exception as exc:
            agent_dependencies._write_agent_audit(
                user,
                action="agent.file.export",
                bot_id=bot_id,
                outcome="FAILED",
                metadata={"error_type": type(exc).__name__},
            )
            raise
        finally:
            with suppress(OSError):
                os.remove(tmp_path)

    return StreamingResponse(
        zip_stream(),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_filename}"; '
                f"filename*=utf-8''{encoded_filename}"
            )
        },
    )
