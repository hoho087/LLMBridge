"""Conversations, history and streaming chat (with optional RAG)."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from ..db import Database, new_id, now_ms
from ..llm import LLMClient, LLMError
from ..rag.loop import RetrievalLoop, Step
from ..rag.retriever import Source
from ..rpc import INVALID_PARAMS, NOT_FOUND, Dispatcher, RpcError, Session, param
from .paging import page_messages

log = logging.getLogger(__name__)

HISTORY_MESSAGES = 20           # how many earlier messages are sent back to the model
FLUSH_INTERVAL_SECONDS = 1.0    # partial answers are saved this often, so a reconnecting client sees progress
REASONING_EFFORTS = {"off", "low", "medium", "high", "xhigh"}
DEFAULT_PAGE_SIZE = 40

BASE_PROMPT = (
    "你是在使用者私人主機上運行的 AI 助理，使用者透過 LocalBridge App 與你對話。"
    "請使用與使用者相同的語言回答。"
)

RAG_PROMPT = (
    "\n\n以下是從使用者私有文件庫檢索到的參考資料，每段以 [n] 編號。"
    "回答時若用到某段資料，請在該句末尾標註編號，例如 [1] 或 [2][3]。"
    "只能引用下列編號；若資料不足以回答，請直接說明，不要編造。\n"
)


RAG_EMPTY_PROMPT = (
    "\n\n使用者啟用了文件庫檢索，但文件庫中沒有找到與這個問題相關的段落。"
    "請在回答開頭明確說明「文件庫中沒有找到相關資料」；若之後仍以一般知識回答，"
    "必須清楚標示那部分不是來自文件庫，也不要使用 [n] 形式的引用。"
)

RAG_ERROR_PROMPT = (
    "\n\n使用者啟用了文件庫檢索，但這次檢索發生錯誤，沒有取得任何文件內容。"
    "請在回答開頭明確說明「文件庫檢索失敗，以下回答未參考文件庫」，也不要使用 [n] 形式的引用。"
)

# RAG outcome of one answer; stored in messages.rag_status and sent in chat.sources.
RAG_OK, RAG_EMPTY, RAG_ERROR = "ok", "empty", "error"


def build_system_prompt(sources: list[Source], rag_status: str | None = None) -> str:
    if rag_status == RAG_EMPTY:
        return BASE_PROMPT + RAG_EMPTY_PROMPT
    if rag_status == RAG_ERROR:
        return BASE_PROMPT + RAG_ERROR_PROMPT
    if not sources:
        return BASE_PROMPT
    parts = [BASE_PROMPT, RAG_PROMPT]
    for s in sources:
        where = f"《{s.filename}》" + (f" 第 {s.page} 頁" if s.page else "")
        parts.append(f"\n[{s.n}] {where}\n{s.text}\n")
    return "".join(parts)


def _message_out(row) -> dict:
    return {
        "id": row["id"],
        "role": row["role"],
        "content": row["content"],
        "reasoning": row["reasoning"],
        "sources": json.loads(row["sources_json"]) if row["sources_json"] else [],
        "status": row["status"],
        "error": row["error"],
        "rag_status": row["rag_status"],
        "rag_error": row["rag_error"],
        "rag_trace": json.loads(row["rag_trace_json"]) if row["rag_trace_json"] else [],
        "created_at": row["created_at"],
    }


class ChatService:
    def __init__(self, db: Database, llm: LLMClient, loop: RetrievalLoop):
        self.db = db
        self.llm = llm
        self.loop = loop
        self._running: dict[str, tuple[str, asyncio.Task]] = {}   # message_id -> (conversation_id, task)

    def register(self, d: Dispatcher) -> None:
        d.register("chat.send", self.send)
        d.register("chat.cancel", self.cancel)
        d.register("conversations.list", self.list_conversations)
        d.register("conversations.get", self.get_conversation)
        d.register("conversations.rename", self.rename_conversation)
        d.register("conversations.delete", self.delete_conversation)

    def recover(self) -> None:
        """Answers that were streaming when the server stopped can never finish."""
        self.db.execute(
            "UPDATE messages SET status = 'interrupted', error = 'server restarted' WHERE status = 'streaming'"
        )

    async def shutdown(self) -> None:
        tasks = [task for _, task in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ---- chat ---------------------------------------------------------------------------

    async def send(self, session: Session, params: dict) -> dict:
        content = param(params, "content", str).strip()
        if not content:
            raise RpcError(INVALID_PARAMS, "content is empty")
        conversation_id = param(params, "conversation_id", str, required=False)
        use_rag = param(params, "use_rag", bool, required=False, default=False)
        model = param(params, "model", str, required=False)
        effort = param(params, "reasoning_effort", str, required=False)
        if effort is not None and effort not in REASONING_EFFORTS:
            raise RpcError(INVALID_PARAMS, f"reasoning_effort must be one of {sorted(REASONING_EFFORTS)}")

        now = now_ms()
        user_message_id, message_id = new_id(), new_id()
        with self.db.transaction():
            if conversation_id:
                if not self.db.one("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)):
                    raise RpcError(NOT_FOUND, "conversation not found")
                self.db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
            else:
                conversation_id = new_id()
                title = content.replace("\n", " ")[:40]
                self.db.execute(
                    "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (conversation_id, title, now, now),
                )
            self.db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, status, created_at) VALUES (?, ?, 'user', ?, 'done', ?)",
                (user_message_id, conversation_id, content, now),
            )
            self.db.execute(
                "INSERT INTO messages (id, conversation_id, role, status, created_at) VALUES (?, ?, 'assistant', 'streaming', ?)",
                (message_id, conversation_id, now + 1),
            )

        task = asyncio.create_task(
            self._generate(session, conversation_id, message_id, content, use_rag, model, effort)
        )
        self._running[message_id] = (conversation_id, task)
        task.add_done_callback(lambda _t: self._running.pop(message_id, None))
        return {"conversation_id": conversation_id, "user_message_id": user_message_id, "message_id": message_id}

    async def cancel(self, session: Session, params: dict) -> dict:
        message_id = param(params, "message_id", str)
        entry = self._running.get(message_id)
        if entry is None:
            return {"cancelled": False}
        entry[1].cancel()
        return {"cancelled": True}

    def _history(self, conversation_id: str, exclude_id: str) -> list[dict]:
        rows = self.db.all(
            """SELECT role, content FROM messages
               WHERE conversation_id = ? AND id != ? AND content != ''
               ORDER BY created_at DESC LIMIT ?""",
            (conversation_id, exclude_id, HISTORY_MESSAGES),
        )
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    async def _generate(
        self,
        session: Session,
        conversation_id: str,
        message_id: str,
        question: str,
        use_rag: bool,
        model: str | None,
        effort: str | None,
    ) -> None:
        content: list[str] = []
        reasoning: list[str] = []
        sources: list[Source] = []
        rag_status: str | None = None
        rag_error: str | None = None
        usage: dict | None = None
        status, error = "done", None
        resolved_model = model

        try:
            history = self._history(conversation_id, exclude_id=message_id)
            resolved_model = await self.llm.resolve_model(model)
            if use_rag:
                # Three distinct outcomes, shown to the user and reflected in the prompt:
                # sources found / nothing relevant above the threshold / retrieval failed.
                trace: list[Step] = []

                def on_step(step: Step) -> None:
                    trace.append(step)
                    session.notify("chat.retrieval", {"message_id": message_id, **step.to_dict()})

                try:
                    # The planner sees the conversation before this question (the last history
                    # entry is the question itself).
                    sources, _ = await self.loop.run(question, history[:-1], resolved_model, on_step)
                    rag_status = RAG_OK if sources else RAG_EMPTY
                except Exception as exc:
                    log.exception("retrieval failed")
                    rag_status, rag_error = RAG_ERROR, f"{type(exc).__name__}: {exc}"[:300]
                self.db.execute(
                    "UPDATE messages SET rag_status = ?, rag_error = ?, rag_trace_json = ? WHERE id = ?",
                    (rag_status, rag_error,
                     json.dumps([s.to_dict() for s in trace], ensure_ascii=False) if trace else None, message_id))
                session.notify("chat.sources", {
                    "message_id": message_id,
                    "status": rag_status,
                    "error": rag_error,
                    "sources": [s.to_dict() for s in sources],
                })

            messages = [{"role": "system", "content": build_system_prompt(sources, rag_status)}]
            messages += history

            last_flush = time.monotonic()
            async for delta in self.llm.stream_chat(messages, model=resolved_model, reasoning_effort=effort):
                if delta.usage:
                    usage = delta.usage
                if not (delta.content or delta.reasoning):
                    continue
                content.append(delta.content)
                reasoning.append(delta.reasoning)
                out = {"message_id": message_id}
                if delta.content:
                    out["content"] = delta.content
                if delta.reasoning:
                    out["reasoning"] = delta.reasoning
                session.notify("chat.delta", out)
                if time.monotonic() - last_flush >= FLUSH_INTERVAL_SECONDS:
                    self._save(message_id, content, reasoning)
                    last_flush = time.monotonic()
        except asyncio.CancelledError:
            status = "cancelled"
        except LLMError as exc:
            status, error = "error", str(exc)
        except Exception:
            log.exception("generation failed")
            status, error = "error", "internal error"

        self._save(message_id, content, reasoning, status=status, error=error,
                   sources=[s.to_dict() for s in sources])
        self.db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now_ms(), conversation_id))
        session.notify("chat.done", {
            "message_id": message_id,
            "conversation_id": conversation_id,
            "status": status,
            "error": error,
            "usage": usage,
            "model": resolved_model,
        })

    def _save(self, message_id: str, content: list[str], reasoning: list[str], *,
              status: str | None = None, error: str | None = None, sources: list[dict] | None = None) -> None:
        sets = ["content = ?", "reasoning = ?"]
        values: list = ["".join(content), "".join(reasoning)]
        if status is not None:
            sets += ["status = ?", "error = ?"]
            values += [status, error]
        if sources is not None:
            sets.append("sources_json = ?")
            values.append(json.dumps(sources, ensure_ascii=False) if sources else None)
        self.db.execute(f"UPDATE messages SET {', '.join(sets)} WHERE id = ?", (*values, message_id))

    # ---- history ------------------------------------------------------------------------

    async def list_conversations(self, session: Session, params: dict) -> dict:
        limit = min(param(params, "limit", int, required=False, default=50), 200)
        before = param(params, "before", int, required=False)
        rows = self.db.all(
            """SELECT c.id, c.title, c.created_at, c.updated_at,
                      (SELECT content FROM messages m WHERE m.conversation_id = c.id AND m.content != ''
                       ORDER BY m.created_at DESC LIMIT 1) AS preview
               FROM conversations c
               WHERE (? IS NULL OR c.updated_at < ?)
               ORDER BY c.updated_at DESC LIMIT ?""",
            (before, before, limit),
        )
        items = [dict(r) | {"preview": (r["preview"] or "")[:80]} for r in rows]
        return {"conversations": items}

    async def get_conversation(self, session: Session, params: dict) -> dict:
        """Newest page of a conversation; pass `before` (a created_at) to page backwards.

        Pages are bounded by count and by encoded size, so a long conversation never
        produces a response larger than one DataChannel message.
        """
        conversation_id = param(params, "id", str)
        limit = max(1, min(param(params, "limit", int, required=False, default=DEFAULT_PAGE_SIZE), 200))
        before = param(params, "before", int, required=False)
        conv = self.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
        if conv is None:
            raise RpcError(NOT_FOUND, "conversation not found")
        rows = self.db.all(
            """SELECT * FROM messages WHERE conversation_id = ? AND (? IS NULL OR created_at < ?)
               ORDER BY created_at DESC LIMIT ?""",
            (conversation_id, before, before, limit + 1),
        )
        page, has_more = page_messages([_message_out(r) for r in rows], limit)
        return {
            "conversation": dict(conv),
            "messages": page,
            "has_more": has_more,
            "next_before": page[0]["created_at"] if has_more and page else None,
        }

    async def rename_conversation(self, session: Session, params: dict) -> dict:
        conversation_id = param(params, "id", str)
        title = param(params, "title", str).strip()[:100]
        if not title:
            raise RpcError(INVALID_PARAMS, "title is empty")
        cur = self.db.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))
        if cur.rowcount == 0:
            raise RpcError(NOT_FOUND, "conversation not found")
        return {"ok": True}

    async def delete_conversation(self, session: Session, params: dict) -> dict:
        conversation_id = param(params, "id", str)
        for conv_id, task in list(self._running.values()):
            if conv_id == conversation_id:
                task.cancel()
        cur = self.db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        if cur.rowcount == 0:
            raise RpcError(NOT_FOUND, "conversation not found")
        return {"ok": True}
