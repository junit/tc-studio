# -*- coding: utf-8 -*-
"""
企业私有知识库与运维手册管理（轻量级 RAG）：
支持文档切片（MD/TXT/DOCX/PDF/JSON）、纯 Python BM25 倒排检索、知识召回与 Prompt 动态注入
"""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
import contextvars
import os
import re
import json
import math
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
import weakref

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback keeps process-local safety
    fcntl = None

from .file_parser import (
    MAX_PDF_FILE_BYTES,
    MAX_PDF_PAGES,
    format_file_size,
    validate_zip_archive,
)
from core.namespace import (
    CANONICAL_DATABASE_FILENAME,
    get_env,
)
from core.persistence import (
    SqliteBotMetadataStore,
    database_path as resolve_database_path,
)
from core.runtime_context import runtime_auth_scope, runtime_user_id, runtime_user_partition

MAX_RAG_TEXT_CHARS = 2_000_000
MAX_RAG_CHUNKS = 5_000
MAX_RAG_PDF_PAGES = MAX_PDF_PAGES
MAX_RAG_QUERY_CHARS = 4_096
MAX_RAG_DOCS_PER_SCOPE = 100
MAX_RAG_BYTES_PER_SCOPE = 50 * 1024 * 1024
MAX_RAG_CHUNK_CHARS = 650
ASYNC_INDEX_THRESHOLD_BYTES = 512 * 1024
HEAVY_RAG_EXTENSIONS = frozenset({"pdf", "docx"})


def tokenize(text: str) -> List[str]:
    """
    中英文混合分词：
    - 英文、数字及下划线标识符切分
    - 中文字符单字 (unigram) + 二元连续字 (bi-gram)，提供极高召回率且无需庞大外部 ML 分词依赖
    """
    if not text:
        return []
    clean = text.lower()
    tokens = []

    # 1. 英文、数字与代码标识符
    words = re.findall(r"[a-z0-9_\-\./:]+", clean)
    tokens.extend(words)

    # 2. 中文单字与二元相邻字
    cn_chars = re.findall(r"[\u4e00-\u9fa5]", clean)
    for i, ch in enumerate(cn_chars):
        tokens.append(ch)
        if i < len(cn_chars) - 1:
            tokens.append(ch + cn_chars[i + 1])

    return tokens


class RagManager:
    """轻量级知识库与文档检索引擎 (Pure Python BM25 + Section Chunking)"""

    def __init__(self, data_root: Optional[str] = None, *, database_url: str | None = None):
        explicit_data_root = data_root is not None
        if not data_root:
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            configured_data_dir = get_env("DATA_DIR")
            data_root = os.path.join(
                configured_data_dir or os.path.join(base_dir, "data"),
                "bots",
            )
        self.data_root = data_root
        if database_url is not None and str(database_url).strip():
            database_target = str(database_url).strip()
        elif explicit_data_root:
            database_target = os.path.join(
                os.path.dirname(os.path.abspath(self.data_root)),
                CANONICAL_DATABASE_FILENAME,
            )
        else:
            database_target = resolve_database_path()
        self.database_path = resolve_database_path(database_target)
        self.metadata_store = SqliteBotMetadataStore(self.database_path)
        self._lock = threading.RLock()
        self._partition_locks_guard = threading.Lock()
        self._partition_locks: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
        self._file_lock_state = threading.local()
        self._index_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rag-index")
        self._futures_lock = threading.Lock()
        self._pending_futures: dict[str, Future[Any]] = {}

    @staticmethod
    def should_async_index(
        filename: str,
        content_len: int,
        explicit_async: bool | None = None,
    ) -> bool:
        if explicit_async is not None:
            return bool(explicit_async)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        return content_len > ASYNC_INDEX_THRESHOLD_BYTES or ext in HEAVY_RAG_EXTENSIONS

    def _get_partition_lock(self, lock_key: str) -> threading.RLock:
        with self._partition_locks_guard:
            lock = self._partition_locks.get(lock_key)
            if lock is None:
                lock = threading.RLock()
                self._partition_locks[lock_key] = lock
            return lock

    def _metadata_scope(self, bot_id: str) -> dict[str, str]:
        """Resolve BOT ownership or the public BOT requester's personal scope."""
        bot_manager = None
        try:
            from core.agent.bot_manager import bot_manager
            bot = bot_manager.get_bot(bot_id)
        except Exception:
            bot = None
        if bot:
            return bot_manager._metadata_scope(bot_id, bot=bot)

        # Standalone callers may use a RagManager without a registered
        # BotManager definition. Preserve that mode while still carrying the
        # authenticated issuer/tenant through the SQLite row.
        active_scope = runtime_auth_scope.get()
        effective_user_id = str(runtime_user_id.get() or "")
        return {
            "issuer": active_scope.issuer,
            "tenant_id": active_scope.tenant_id,
            "owner_subject": (
                "" if effective_user_id == "local" else effective_user_id
            ),
        }

    def _bot_scope_matches_runtime(self, bot_id: str) -> bool:
        """Fail closed when the authenticated tenant cannot own this BOT."""
        try:
            from core.agent.bot_manager import bot_manager

            bot = bot_manager.get_bot(bot_id)
            if bot is None:
                # A standalone RagManager can still be used before a
                # BotManager definition exists.
                return True
            active_scope = runtime_auth_scope.get()
            return bot_manager.bot_scope_matches(
                bot,
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
            )
        except Exception:
            return False

    def _get_kb_dir(self, bot_id: str) -> str:
        bot_root = os.path.join(self.data_root, bot_id)
        from core.agent.bot_manager import bot_manager

        bot = bot_manager.get_bot(bot_id)
        partition = runtime_user_partition()
        if bot and bot.visibility == "public" and partition is not None:
            # Never import unowned pre-auth public knowledge into a signed-in
            # user's scope. Its root directory stays quarantined.
            bot_root = os.path.join(bot_root, "users", partition)
        kb_dir = os.path.join(bot_root, "knowledge")
        os.makedirs(kb_dir, mode=0o700, exist_ok=True)
        os.chmod(kb_dir, 0o700)
        files_dir = os.path.join(kb_dir, "files")
        os.makedirs(files_dir, mode=0o700, exist_ok=True)
        os.chmod(files_dir, 0o700)
        return kb_dir

    def _document_blob_uri(self, bot_id: str, stored_name: str) -> str:
        path = self._safe_document_file_path(bot_id, stored_name)
        if path is None:
            raise ValueError("知识库文件路径无效")
        return "local://" + os.path.relpath(path, os.path.dirname(os.path.abspath(self.data_root))).replace(os.sep, "/")

    def _safe_document_file_path(
        self,
        bot_id: str,
        stored_name: Any,
    ) -> Optional[str]:
        """Resolve a stored RAG Blob only inside the BOT files directory."""
        if not isinstance(stored_name, str) or not stored_name:
            return None
        if (
            os.path.isabs(stored_name)
            or os.path.basename(stored_name) != stored_name
            or stored_name in {".", ".."}
        ):
            return None
        kb_dir = self._get_kb_dir(bot_id)
        files_dir = os.path.join(kb_dir, "files")
        if os.path.islink(files_dir):
            return None
        base_path = os.path.abspath(files_dir)
        target_path = os.path.abspath(os.path.join(files_dir, stored_name))
        try:
            if os.path.commonpath((base_path, target_path)) != base_path:
                return None
        except ValueError:
            return None
        resolved_base = os.path.realpath(base_path)
        resolved_target = os.path.realpath(target_path)
        if resolved_base != base_path:
            return None
        try:
            if os.path.commonpath((resolved_base, resolved_target)) != resolved_base:
                return None
        except ValueError:
            return None
        if os.path.lexists(target_path) and os.path.islink(target_path):
            return None
        return target_path

    @contextmanager
    def _storage_lock(self, bot_id: str):
        """Serialize one BOT partition's RAG read/modify/write transaction across threads and workers."""
        kb_dir = self._get_kb_dir(bot_id)
        lock_path = os.path.join(kb_dir, ".rag.lock")
        lock_key = os.path.abspath(lock_path)
        held = getattr(self._file_lock_state, "held", set())
        if lock_key in held:
            yield
            return

        partition_lock = self._get_partition_lock(lock_key)
        with partition_lock:
            if fcntl is None:
                yield
                return
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                with suppress(OSError):
                    os.chmod(lock_path, 0o600)
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                except OSError as exc:
                    raise RuntimeError(f"无法获取知识库文件锁: {lock_path}") from exc
                self._file_lock_state.held = held | {lock_key}
                try:
                    yield
                finally:
                    self._file_lock_state.held = held
                    with suppress(OSError):
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def list_documents(self, bot_id: str) -> List[Dict[str, Any]]:
        """列出指定智能体挂载的所有企业知识库与手册文档"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return []
            scope = self._metadata_scope(bot_id)
            return self.metadata_store.list_rag_documents(bot_id, **scope)

    def get_document(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """获取单个文档元数据"""
        docs = self.list_documents(bot_id)
        for d in docs:
            if d.get("id") == doc_id:
                return d
        return None

    def get_document_file_path(self, bot_id: str, doc_id: str) -> Optional[str]:
        """获取文档原始文件绝对路径"""
        doc = self.get_document(bot_id, doc_id)
        if not doc:
            return None
        self._get_kb_dir(bot_id)
        stored_name = doc.get("stored_name")
        if stored_name:
            path = self._safe_document_file_path(bot_id, stored_name)
            if path and os.path.isfile(path):
                return path
        return None

    def extract_text_from_bytes(self, filename: str, content: bytes) -> str:
        """从各类型文件中提取文本（MD/TXT/DOCX/PDF/JSON/CSV）"""
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

        if ext in ("md", "txt", "log", "yaml", "yml", "ini"):
            for enc in ("utf-8", "gbk", "latin-1"):
                try:
                    return content.decode(enc)
                except UnicodeDecodeError:
                    continue
            return content.decode("utf-8", errors="replace")

        elif ext == "json":
            try:
                parsed = json.loads(content.decode("utf-8", errors="replace"))
                return json.dumps(parsed, ensure_ascii=False, indent=2)
            except Exception:
                return content.decode("utf-8", errors="replace")

        elif ext == "docx":
            import io
            import docx
            validate_zip_archive(content)
            doc_file = io.BytesIO(content)
            doc = docx.Document(doc_file)
            paras = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    row_texts = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if row_texts:
                        paras.append(" | ".join(row_texts))
            return "\n\n".join(paras)

        elif ext == "pdf":
            import io
            import pypdf
            if len(content) > MAX_PDF_FILE_BYTES:
                raise ValueError(
                    f"PDF 文件超过 {MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制"
                )
            pdf_file = io.BytesIO(content)
            reader = pypdf.PdfReader(pdf_file)
            if len(reader.pages) > MAX_RAG_PDF_PAGES:
                raise ValueError(f"PDF 页数超过 {MAX_RAG_PDF_PAGES} 页限制")
            pages = []
            for idx, page in enumerate(reader.pages):
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(f"--- [第 {idx + 1} 页] ---\n{text.strip()}")
            return "\n\n".join(pages)

        elif ext in ("csv", "tsv"):
            for enc in ("utf-8", "gbk"):
                try:
                    return content.decode(enc)
                except UnicodeDecodeError:
                    continue
            return content.decode("utf-8", errors="replace")

        else:
            return content.decode("utf-8", errors="replace")

    def chunk_text(self, text: str, doc_title: str) -> List[Dict[str, Any]]:
        """
        结构化切片：
        1. 优先按 Markdown 标题或段落分块
        2. 控制单个切片大小在 300~700 字符之间，带有上下文重叠
        """
        chunks = []
        if not text.strip():
            return chunks

        # 检查是否包含 Markdown 标题；超长单行（如无换行 JSON）强制切分为有界片段
        lines: list[str] = []
        for raw_line in text.split("\n"):
            if len(raw_line) <= MAX_RAG_CHUNK_CHARS:
                lines.append(raw_line)
            else:
                for start in range(0, len(raw_line), MAX_RAG_CHUNK_CHARS):
                    lines.append(raw_line[start : start + MAX_RAG_CHUNK_CHARS])

        current_header = doc_title
        current_chunk_lines: list[str] = []
        current_chunk_len = 0

        for line in lines:
            header_match = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
            if header_match:
                # 遇到新标题且已有内容，结算上一块
                if current_chunk_lines:
                    chunk_text = "\n".join(current_chunk_lines).strip()
                    if chunk_text:
                        chunks.append({
                            "title": current_header,
                            "content": chunk_text
                        })
                    current_chunk_lines = []
                    current_chunk_len = 0
                current_header = header_match.group(2).strip()

            current_chunk_lines.append(line)
            current_chunk_len += len(line) + 1

            # 超过阈值 (650 字符) 切割一块；超长强制行切片不做重复叠加
            if current_chunk_len >= MAX_RAG_CHUNK_CHARS:
                chunk_text = "\n".join(current_chunk_lines).strip()
                if chunk_text:
                    chunks.append({
                        "title": current_header,
                        "content": chunk_text
                    })
                if len(line) >= MAX_RAG_CHUNK_CHARS:
                    current_chunk_lines = []
                    current_chunk_len = 0
                else:
                    overlap = current_chunk_lines[-2:] if len(current_chunk_lines) >= 2 else []
                    current_chunk_lines = list(overlap)
                    current_chunk_len = sum(len(l) + 1 for l in overlap)

        if current_chunk_lines:
            chunk_text = "\n".join(current_chunk_lines).strip()
            if chunk_text:
                chunks.append({
                    "title": current_header,
                    "content": chunk_text
                })

        return chunks

    def add_document(
        self,
        bot_id: str,
        filename: str,
        content: bytes,
        tags: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        上传并挂载新知识库文件：解析文本 -> 智能切片 -> 计算词频与 Token -> 写入本地索引
        """
        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        safe_filename = os.path.basename(filename)

        # Parse before taking the cross-process write lock.  The lock only
        # covers the read/modify/write transaction, so a slow PDF parser does
        # not block unrelated readers for the whole extraction lifetime.
        text = self.extract_text_from_bytes(safe_filename, content)
        if len(text) > MAX_RAG_TEXT_CHARS:
            raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
        raw_chunks = self.chunk_text(text, safe_filename)
        if len(raw_chunks) > MAX_RAG_CHUNKS:
            raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")

        doc_id = f"doc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        chunks_data = []
        for idx, rc in enumerate(raw_chunks):
            chunk_id = f"{doc_id}_c{idx}"
            c_text = rc["content"]
            tokens = tokenize(f"{rc['title']} {c_text}")
            chunks_data.append({
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "doc_name": safe_filename,
                "index": idx,
                "title": rc["title"],
                "content": c_text,
                "tokens": tokens,
                "token_count": len(tokens)
            })

        stored_name = f"{doc_id}_{safe_filename}"
        doc_meta = {
            "id": doc_id,
            "name": safe_filename,
            "stored_name": stored_name,
            "file_type": ext,
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": len(chunks_data),
            "enabled": True,
            "status": "ENABLED",
            "index_status": "ready",
            "error_message": "",
            "tags": tags or ["运维手册", "业务规范"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": text[:200].strip()
        }

        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                raise PermissionError("当前认证范围无权访问该智能体的知识库")
            scope = self._metadata_scope(bot_id)
            existing_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            if len(existing_docs) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            existing_bytes = sum(int(d.get("size", 0) or 0) for d in existing_docs)
            if existing_bytes + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(
                    f"当前知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)"
                )
            self._get_kb_dir(bot_id)
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            if stored_path is None:
                raise ValueError("知识库文件名不安全")
            temp_path = f"{stored_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, stored_path)
                blob_uri = self._document_blob_uri(bot_id, stored_name)
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(blob_uri, content)
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=doc_meta,
                    chunks=chunks_data,
                    blob_uri=blob_uri,
                    **self._metadata_scope(bot_id),
                )
            except Exception:
                # The SQLite adapter rolls back its own transaction.  Keep
                # the outer operation safe for fault-injected/custom
                # adapters too: a failure after a commit must not leave a
                # document row whose Blob has already been removed.
                with suppress(Exception):
                    self.metadata_store.delete_rag_document(
                        bot_id,
                        doc_id,
                        **self._metadata_scope(bot_id),
                    )
                with suppress(OSError):
                    os.remove(temp_path)
                with suppress(OSError):
                    os.remove(stored_path)
                raise

            return doc_meta

    def _submit_index_worker(self, bot_id: str, doc_id: str) -> Future[Any]:
        ctx = contextvars.copy_context()
        fut = self._index_executor.submit(ctx.run, self._index_document_worker, bot_id, doc_id)
        with self._futures_lock:
            self._pending_futures[doc_id] = fut

        def _cleanup(done_fut: Future[Any]) -> None:
            with self._futures_lock:
                if self._pending_futures.get(doc_id) is done_fut:
                    self._pending_futures.pop(doc_id, None)

        fut.add_done_callback(_cleanup)
        return fut

    def _shared_blob_store(self):
        from core.blob_store import SharedBlobStore

        meta_path = getattr(getattr(self, "metadata_store", None), "path", None)
        return SharedBlobStore(meta_path if isinstance(meta_path, str) else None)

    def enqueue_document(
        self,
        bot_id: str,
        filename: str,
        content: bytes,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """落盘原文件并以 INDEXING 状态入库，立即返回并交由后台线程执行解析与切片。"""
        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        safe_filename = os.path.basename(filename)
        doc_id = f"doc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        stored_name = f"{doc_id}_{safe_filename}"
        doc_meta = {
            "id": doc_id,
            "name": safe_filename,
            "stored_name": stored_name,
            "file_type": ext,
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": 0,
            "enabled": False,
            "status": "INDEXING",
            "index_status": "indexing",
            "error_message": "",
            "tags": tags or ["运维手册", "业务规范"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": "",
        }

        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                raise PermissionError("当前认证范围无权访问该智能体的知识库")
            scope = self._metadata_scope(bot_id)
            existing_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            if len(existing_docs) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            existing_bytes = sum(int(d.get("size", 0) or 0) for d in existing_docs)
            if existing_bytes + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(
                    f"当前知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)"
                )
            self._get_kb_dir(bot_id)
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            if stored_path is None:
                raise ValueError("知识库文件名不安全")
            temp_path = f"{stored_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, stored_path)
                blob_uri = self._document_blob_uri(bot_id, stored_name)
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(blob_uri, content)
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=doc_meta,
                    chunks=[],
                    blob_uri=blob_uri,
                    **scope,
                )
            except Exception:
                with suppress(Exception):
                    self.metadata_store.delete_rag_document(bot_id, doc_id, **scope)
                with suppress(OSError):
                    os.remove(temp_path)
                with suppress(OSError):
                    os.remove(stored_path)
                raise

        self._submit_index_worker(bot_id, doc_id)
        return doc_meta

    def _index_document_worker(self, bot_id: str, doc_id: str) -> None:
        doc = self.get_document(bot_id, doc_id)
        if doc is None:
            return
        safe_filename = str(doc.get("name") or doc_id)
        stored_name = str(doc.get("stored_name") or "")
        stored_path = self._safe_document_file_path(bot_id, stored_name)
        blob_store = self._shared_blob_store()
        if stored_path and not os.path.lexists(stored_path) and blob_store.enabled:
            blob_uri = str(doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name))
            blob_store.hydrate_to_path(blob_uri, stored_path)

        try:
            if not stored_path or not os.path.isfile(stored_path):
                raise FileNotFoundError("原始文档文件不存在，无法完成索引")
            with open(stored_path, "rb") as stream:
                content = stream.read()
            text = self.extract_text_from_bytes(safe_filename, content)
            if len(text) > MAX_RAG_TEXT_CHARS:
                raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
            raw_chunks = self.chunk_text(text, safe_filename)
            if len(raw_chunks) > MAX_RAG_CHUNKS:
                raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")

            chunks_data = []
            for idx, rc in enumerate(raw_chunks):
                chunk_id = f"{doc_id}_c{idx}"
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunks_data.append({
                    "chunk_id": chunk_id,
                    "doc_id": doc_id,
                    "doc_name": safe_filename,
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "tokens": tokens,
                    "token_count": len(tokens),
                })

            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    # User deleted the document while indexing; never resurrect it.
                    return
                updated_meta = {
                    **latest,
                    "chunks_count": len(chunks_data),
                    "enabled": True,
                    "status": "ENABLED",
                    "index_status": "ready",
                    "error_message": "",
                    "preview": text[:200].strip(),
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=updated_meta,
                    chunks=chunks_data,
                    blob_uri=self._document_blob_uri(bot_id, stored_name),
                    **scope,
                )
        except Exception as exc:
            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    return
                failed_meta = {
                    **latest,
                    "chunks_count": 0,
                    "enabled": False,
                    "status": "FAILED",
                    "index_status": "failed",
                    "error_message": str(exc)[:500],
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=failed_meta,
                    chunks=[],
                    blob_uri=self._document_blob_uri(bot_id, stored_name) if stored_name else None,
                    **scope,
                )

    def retry_document(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """重试失败文档的后台解析与切片索引。"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if doc is None:
                return None
            if doc.get("index_status") == "indexing":
                return doc
            stored_name = str(doc.get("stored_name") or "")
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            blob_store = self._shared_blob_store()
            if stored_path and not os.path.lexists(stored_path) and blob_store.enabled:
                blob_uri = str(doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name))
                blob_store.hydrate_to_path(blob_uri, stored_path)
            if not stored_path or not os.path.isfile(stored_path):
                raise ValueError("原始文档文件已缺失，请重新上传")
            retrying_meta = {
                **doc,
                "chunks_count": 0,
                "enabled": False,
                "status": "INDEXING",
                "index_status": "indexing",
                "error_message": "",
            }
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=retrying_meta,
                chunks=[],
                blob_uri=self._document_blob_uri(bot_id, stored_name),
                **scope,
            )

        self._submit_index_worker(bot_id, doc_id)
        return retrying_meta

    def wait_for_indexing(self, doc_id: str | None = None, timeout: float = 10.0) -> None:
        """Wait for one or all queued async RAG indexing jobs (used in tests)."""
        with self._futures_lock:
            if doc_id is not None:
                fut = self._pending_futures.get(doc_id)
                targets = [fut] if fut is not None else []
            else:
                targets = list(self._pending_futures.values())
        for fut in targets:
            fut.result(timeout=timeout)

    def toggle_document(self, bot_id: str, doc_id: str, enabled: Optional[bool] = None) -> bool:
        """启用或禁用某篇文档参与 RAG 语义检索"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return False
            scope = self._metadata_scope(bot_id)
            return self.metadata_store.toggle_rag_document(
                bot_id,
                doc_id,
                enabled,
                **scope,
            )

    def delete_document(self, bot_id: str, doc_id: str) -> bool:
        """删除挂载的文档及其索引切片"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return False
            scope = self._metadata_scope(bot_id)
            target = self.metadata_store.delete_rag_document(
                bot_id,
                doc_id,
                **scope,
            )
            if not target:
                return False

            self._get_kb_dir(bot_id)
            stored_name = target.get("stored_name")
            fpath = self._safe_document_file_path(bot_id, stored_name)
            if fpath and os.path.isfile(fpath):
                with suppress(OSError):
                    os.remove(fpath)
            blob_store = self._shared_blob_store()
            if blob_store.enabled:
                blob_uri = str(target.get("blob_uri") or (self._document_blob_uri(bot_id, stored_name) if stored_name else ""))
                if blob_uri:
                    with suppress(Exception):
                        blob_store.delete_blob(blob_uri)

            return True

    def delete_documents_batch(self, bot_id: str, doc_ids: List[str]) -> Dict[str, Any]:
        """批量删除挂载的知识库文档、索引切片与磁盘原文件。"""
        requested = list(dict.fromkeys(str(item).strip() for item in doc_ids if str(item).strip()))
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return {"deleted_ids": [], "deleted_count": 0, "not_found_ids": requested}
            scope = self._metadata_scope(bot_id)
            deleted_docs = self.metadata_store.batch_delete_rag_documents(
                bot_id,
                requested,
                **scope,
            )
            deleted_ids = [str(item.get("id")) for item in deleted_docs if item.get("id")]
            deleted_set = set(deleted_ids)
            not_found = [item for item in requested if item not in deleted_set]

            self._get_kb_dir(bot_id)
            blob_store = self._shared_blob_store()
            for item in deleted_docs:
                stored_name = item.get("stored_name")
                fpath = self._safe_document_file_path(bot_id, stored_name)
                if fpath and os.path.isfile(fpath):
                    with suppress(OSError):
                        os.remove(fpath)
                if blob_store.enabled:
                    blob_uri = str(item.get("blob_uri") or (self._document_blob_uri(bot_id, stored_name) if stored_name else ""))
                    if blob_uri:
                        with suppress(Exception):
                            blob_store.delete_blob(blob_uri)

            return {
                "deleted_ids": deleted_ids,
                "deleted_count": len(deleted_ids),
                "not_found_ids": not_found,
            }

    def search(
        self,
        bot_id: str,
        query: str,
        top_k: int = 4,
        min_score: float = 0.05
    ) -> List[Dict[str, Any]]:
        query = str(query or "").strip()
        if len(query) > MAX_RAG_QUERY_CHARS:
            raise ValueError(
                f"知识库检索问题不能超过 {MAX_RAG_QUERY_CHARS} 个字符"
            )
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return []
            return self._search_unlocked(
                bot_id,
                query,
                top_k=top_k,
                min_score=min_score,
            )

    def _search_unlocked(
        self,
        bot_id: str,
        query: str,
        top_k: int = 4,
        min_score: float = 0.05
    ) -> List[Dict[str, Any]]:
        """
        基于 BM25 算法的高性能检索：
        - 仅对已启用的文档切片进行评分
        - 支持中英文分词与标题加权
        - 计算精确的相关度分数
        """
        if not self._bot_scope_matches_runtime(bot_id):
            return []
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        # 1. SQL 层直接过滤已启用的文档切片
        active_chunks = self.metadata_store.list_rag_chunks(
            bot_id,
            enabled_only=True,
            **self._metadata_scope(bot_id),
        )
        if not active_chunks:
            return []

        query_tokens = tokenize(clean_query)
        if not query_tokens:
            return []

        # 2. 统计语料库全局参数
        N = len(active_chunks)
        total_len = sum(len(c.get("tokens", [])) for c in active_chunks)
        avgdl = total_len / N if N > 0 else 1.0

        # 文档频率 df(q): 包含 token q 的切片数量
        df: Dict[str, int] = {}
        for c in active_chunks:
            chunk_tokens_set = set(c.get("tokens", []))
            for qt in set(query_tokens):
                if qt in chunk_tokens_set:
                    df[qt] = df.get(qt, 0) + 1

        # 3. 计算 BM25 得分
        k1 = 1.5
        b = 0.75
        scored_chunks = []

        for c in active_chunks:
            c_tokens = c.get("tokens", [])
            doc_len = len(c_tokens)
            score = 0.0

            # 词频统计 tf
            token_freq: Dict[str, int] = {}
            for t in c_tokens:
                token_freq[t] = token_freq.get(t, 0) + 1

            for qt in query_tokens:
                n_qt = df.get(qt, 0)
                if n_qt == 0:
                    continue
                # 经典 BM25 IDF
                idf = math.log(1.0 + (N - n_qt + 0.5) / (n_qt + 0.5))
                tf = token_freq.get(qt, 0)
                if tf > 0:
                    term_score = idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (doc_len / avgdl)))
                    score += term_score

            # 标题包含加权：若标题直接包含关键词，给予额外权重
            title = c.get("title", "")
            for qt in query_tokens:
                if len(qt) >= 2 and qt in title.lower():
                    score += 0.8

            if score >= min_score:
                scored_chunks.append({
                    "chunk_id": c.get("chunk_id"),
                    "doc_id": c.get("doc_id"),
                    "doc_name": c.get("doc_name"),
                    "title": c.get("title"),
                    "content": c.get("content"),
                    "score": round(score, 3)
                })

        # 按得分从高到低排序截取 top_k
        scored_chunks.sort(key=lambda x: x["score"], reverse=True)
        return scored_chunks[:top_k]

    def format_chunks_for_prompt(self, chunks: List[Dict[str, Any]]) -> str:
        """将检索到的切片格式化为规范的 Prompt 注入段落"""
        if not chunks:
            return ""
        lines = [
            "## 📚 企业私有知识库与运维手册实时召回参考 (Mounted Runbooks & KB)",
            "系统已从挂载的私有业务文档中自动检索到以下最相关的内部规范或排障依据，请优先采纳并结合分析：",
            ""
        ]
        for idx, chk in enumerate(chunks, 1):
            doc_name = chk.get("doc_name", "知识文档")
            title = chk.get("title", "相关章节")
            content = chk.get("content", "").strip()
            score = chk.get("score", 0)
            lines.append(f"### [参考 {idx}] 《{doc_name}》- {title} (相关度: {score})")
            lines.append(f"```text\n{content}\n```\n")

        return "\n".join(lines)


rag_manager = RagManager()
