"""Conversations, history and streaming chat (with optional RAG)."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from ..db import Database, new_id, now_ms
from ..llm import LLMClient, LLMError
from ..rag.retriever import Retriever, Source
from ..rpc import INVALID_PARAMS, NOT_FOUND, Dispatcher, RpcError, Session, param

log = logging.getLogger(__name__)

HISTORY_MESSAGES = 20           # how many earlier messages are sent back to the model
FLUSH_INTERVAL_SECONDS = 1.0    # partial answers are saved this often, so a reconnecting client sees progress
REASONING_EFFORTS = {"off", "low", "medium", "high", "xhigh"}

BASE_PROMPT = (
    "你是在使用者私人主機上運行的 AI 助理，使用者透過 LocalBridge App 與你對話。"
    "請使用與使用者相同的語言回答。"
)

RAG_PROMPT = (
    "\n\n以下是從使用者私有文件庫檢索到的參考資料，每段以 [n] 編號。"
    "回答時若用到某段資料，請在該句末尾標註編號，例如 [1] 或 [2][3]。"
    "只能引用下列編號；若資料不足以回答，請直接說明，不要編造。\n"
)


def build_system_prompt(sources: list[Source]) -> str:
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
        "created_at": row["created_at"],
    }


class ChatService:
    def __init__(self, db: Database, llm: LLMClient, retriever: Retriever):
        self.db = db
        self.llm = llm
        self.retriever = retriever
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
        usage: dict | None = None
        status, error = "done", None
        resolved_model = model

        try:
            if use_rag:
                try:
                    sources = await self.retriever.search(question)
                except Exception:
                    log.exception("retrieval failed")
                    session.notify("chat.warning", {"message_id": message_id, "message": "文件檢索失敗，本次回答不使用文件庫"})
                session.notify("chat.sources", {"message_id": message_id, "sources": [s.to_dict() for s in sources]})

            messages = [{"role": "system", "content": build_system_prompt(sources)}]
            messages += self._history(conversation_id, exclude_id=message_id)
            resolved_model = await self.llm.resolve_model(model)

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
                   sources=[s.to_dict(snippet=True) for s in sources])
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
        conversation_id = param(params, "id", str)
        conv = self.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
        if conv is None:
            raise RpcError(NOT_FOUND, "conversation not found")
        rows = self.db.all(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at", (conversation_id,)
        )
        return {"conversation": dict(conv), "messages": [_message_out(r) for r in rows]}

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
