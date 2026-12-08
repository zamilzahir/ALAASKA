from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from backend.auth import get_current_user, http_bearer
from backend.models import ChatRequest
from backend.db_mongo import conversations_collection
from backend.db_assignments import student_assignments_collection
from backend.chroma_query import query_homework
from backend.tutor_prompts import GENERAL_RULES, general_prompt_with_reference, refresh_assignment_rules, split_check, needs_guard, guard_messages, RULES_VERSION, CHECK_REMINDER, latest_answer_note, request_type, is_false_refusal, FALSE_REFUSAL_NOTE
from backend.config import OPENAI_API_KEY, MODEL_ID, ASSIGNMENT_MODEL_ID, SUMMARIZE_MODEL_ID
from openai import AsyncOpenAI
from datetime import datetime, timezone
import uuid
import logging
import re

logger = logging.getLogger(__name__)
router = APIRouter()

client = AsyncOpenAI(api_key=OPENAI_API_KEY)

SYSTEM_PROMPT = GENERAL_RULES

async def summarize_title(text: str) -> str:
    try:
        resp = await client.chat.completions.create(
            model=SUMMARIZE_MODEL_ID,
            messages=[
                {"role": "system", "content": "Give a 4-word title to this message. Do not reveal the answer in this summary."},
                {"role": "user", "content": text}
            ],
            temperature=0.3
        )
        return (resp.choices[0].message.content or "").strip().strip('"')
    except Exception as e:
        logger.warning(f"Title summarization failed: {e}")
        s = (text or "").strip()
        return s if len(s) <= 50 else s[:50] + "..."

def now_utc():
    return datetime.now(timezone.utc)

def now_utc_iso():
    """Return current UTC time as ISO string for message timestamps"""
    return datetime.now(timezone.utc).isoformat()


def parse_iso_timestamp(timestamp: str):
    """Parse ISO timestamp safely for metadata calculations."""
    if not timestamp:
        return None
    try:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except Exception:
        return None


def lexical_richness(text: str) -> float:
    """Simple type-token ratio used as a lightweight style marker."""
    if not text:
        return 0.0
    words = re.findall(r"\b\w+\b", text.lower())
    if not words:
        return 0.0
    return round(len(set(words)) / len(words), 4)

def create_message(role: str, content: str, extra: dict = None) -> dict:
    """
    Create a message with ML analysis metadata.
    Includes timestamp, char_count, word_count for behavioral analysis.
    """
    msg = {
        "role": role,
        "content": content,
        "timestamp": now_utc_iso(),
        "char_count": len(content),
        "word_count": len(content.split()) if content else 0
    }
    if extra:
        msg.update(extra)
    return msg


# ========== GET ALL CONVERSATIONS ==========

@router.get("/conversations")
async def get_conversations(auth: HTTPAuthorizationCredentials = Depends(http_bearer)):
    """Get all conversations for the current user"""
    user = await get_current_user(auth)
    user_id = user["auth0_id"]
    
    cursor = conversations_collection.find(
        {"user_id": user_id, "is_deleted": False},
        {"_id": 0}
    ).sort("updated_at", -1)
    
    conversations = []
    async for conv in cursor:
        conversations.append({
            "chat_id": conv["chat_id"],
            "summary": conv.get("summary", "New Chat"),
            "created_at": conv["created_at"].isoformat() if "created_at" in conv else None,
            "updated_at": conv["updated_at"].isoformat() if "updated_at" in conv else None,
            "is_assignment_chat": conv.get("is_assignment_chat", False)
        })
    
    return conversations


# ========== GET SINGLE CONVERSATION WITH METADATA ==========

@router.get("/conversation/{chat_id}")
async def get_conversation(
    chat_id: str,
    auth: HTTPAuthorizationCredentials = Depends(http_bearer)
):
    """Get conversation messages with metadata"""
    user = await get_current_user(auth)
    user_id = user["auth0_id"]
    user_email = user["email"].lower()
    is_grader = user.get("is_grader", False)  #  Changed from is_admin

    #  Graders can view any conversation
    if is_grader:
        conversation = await conversations_collection.find_one({
            "chat_id": chat_id,
            "is_deleted": False
        })
    else:
        conversation = await conversations_collection.find_one({
            "chat_id": chat_id,
            "user_id": user_id,
            "is_deleted": False
        })

    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # Build metadata
    metadata = {
        "is_assignment_chat": conversation.get("is_assignment_chat", False),
        "assignment_id": None,
        "assignment_title": None,
        "question_id": None,
        "question_number": None,
        "has_submitted": False,
        "submitted_message_index": None,
        "attempts": 0,
        "is_grader_view": is_grader and conversation.get("user_id") != user_id  #  Changed
    }

    # If assignment chat, fetch question details
    if conversation.get("is_assignment_chat"):
        assignment_id = conversation.get("assignment_id")
        question_id = conversation.get("question_id")
        
        metadata["assignment_id"] = assignment_id
        metadata["question_id"] = question_id

        #  For grader view, find the student who owns this conversation
        if is_grader and conversation.get("user_id") != user_id:
            from backend.db_mongo import users_collection
            conversation_owner = await users_collection.find_one({"auth0_id": conversation.get("user_id")})
            if conversation_owner:
                user_email = conversation_owner["email"].lower()

        # Get student assignment
        student_assignment = await student_assignments_collection.find_one({
            "assignment_id": assignment_id,
            "student_email": user_email
        })

        if student_assignment:
            metadata["assignment_title"] = student_assignment.get("title", "Assignment")
            
            for q in student_assignment.get("questions", []):
                if q["question_id"] == question_id:
                    metadata["question_number"] = q.get("number", "")
                    metadata["has_submitted"] = q.get("student_solution") is not None
                    metadata["submitted_message_index"] = q.get("submitted_message_index")
                    metadata["attempts"] = q.get("attempts", 0)
                    break

    # Return messages with metadata
    messages = conversation.get("messages", [])
    
    return {
        "messages": messages,
        "metadata": metadata
    }

# ========== DELETE CONVERSATION ==========

@router.put("/conversation/{chat_id}/delete")
async def delete_conversation(chat_id: str, auth: HTTPAuthorizationCredentials = Depends(http_bearer)):
    """Soft delete a conversation"""
    user = await get_current_user(auth)
    user_id = user["auth0_id"]
    
    result = await conversations_collection.update_one(
        {"chat_id": chat_id, "user_id": user_id},
        {"$set": {"is_deleted": True}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    return {"message": "Conversation deleted successfully"}


# ========== START NEW CHAT ==========

@router.post("/chat/start")
async def start_chat(auth: HTTPAuthorizationCredentials = Depends(http_bearer)):
    user = await get_current_user(auth)
    user_id = user["auth0_id"]

    chat_id = uuid.uuid4().hex
    initial_messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "assistant", "content": "Hi! Welcome to ALAASKA. How can I help you today?"}
    ]

    conversation_doc = {
        "chat_id": chat_id,
        "user_id": user_id,
        "messages": initial_messages,
        "summary": "New Chat",
        "created_at": now_utc(),
        "updated_at": now_utc(),
        "is_deleted": False,
        "is_assignment_chat": False,
        "assignment_id": None,
        "question_id": None,
    }

    await conversations_collection.insert_one(conversation_doc)

    return {
        "response": initial_messages[1]["content"],
        "chat_id": chat_id,
        "history": initial_messages
    }


# ========== WRITING-PAD DRAWINGS ==========
import base64 as _b64
import re as _re
from backend.db_mongo import db as _db

import os as _os
_FIGURE_REF = _re.compile(r"!\[[^\]]*\]\(/figures/([0-9a-fA-F-]{36})\)")
_MAX_IMAGES = 6  # newest drawings only, to keep requests small


async def attach_drawings_for_model(messages_for_api: list) -> list:
    refs = [(i, fid) for i, m in enumerate(messages_for_api) if m["role"] == "user"
            for fid in _FIGURE_REF.findall(m.get("content") or "")]
    keep = {fid for _, fid in refs[-_MAX_IMAGES:]}
    if not keep:
        return messages_for_api
    logger.warning(f"[DRAWINGS] looking up {len(keep)} drawing(s)")
    pngs = {}
    async for doc in _db["question_figures"].find({"figure_id": {"$in": list(keep)}}, {"figure_id": 1, "png": 1}):
        pngs[doc["figure_id"]] = _b64.b64encode(bytes(doc["png"])).decode()
    out = []
    for m in messages_for_api:
        ids = [f for f in _FIGURE_REF.findall(m.get("content") or "") if f in pngs] if m["role"] == "user" else []
        if not ids:
            out.append(m)
            continue
        text = _FIGURE_REF.sub(
            "(The student attached an image here: a writing-pad drawing or an uploaded photo/PDF page. "
            "It is included below. You CAN see it: look at it carefully and respond to what it shows, "
            "e.g. read handwriting, math, node labels and edges.)",
            m["content"],
        )
        parts = [{"type": "text", "text": text}]
        parts += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pngs[f]}"}} for f in ids]
        out.append({"role": "user", "content": parts})
    logger.warning(f"[DRAWINGS] referenced={len(refs)} found_in_db={len(pngs)} sent_to_model={sum(1 for m in out if isinstance(m['content'], list))}")
    # If the newest message has a drawing, remind the model it can see images
    # (earlier replies in the chat may have wrongly said it can't).
    if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
        out.insert(len(out) - 1, {"role": "system", "content": (
            "The next student message includes images of their work (writing-pad drawings or uploaded files). "
            "You can see images. Look at the image and respond to exactly what it shows (node labels, edges, "
            "math). Ignore any earlier reply in this chat that said you cannot view images. "
            "Keep following your tutoring rules (guide, don't give the final answer)."
        )})
    return out


def newest_has_drawing(messages_for_api: list) -> bool:
    return bool(messages_for_api) and isinstance(messages_for_api[-1].get("content"), list)


# Reading drawings needs a stronger vision model; only used for messages with a drawing.
DRAWING_MODEL_ID = _os.getenv("DRAWING_MODEL_ID", "gpt-4o")


# ========== SEND CHAT MESSAGE ==========

@router.get("/tutor-version")
async def tutor_version():
    """Which tutor rules this backend is running (no login needed, shows no secrets)."""
    return {"rules_version": RULES_VERSION, "private_check": True, "answer_guard": True}


@router.post("/chat")
async def chat(request: ChatRequest, auth: HTTPAuthorizationCredentials = Depends(http_bearer)):
    user = await get_current_user(auth)
    user_id = user["auth0_id"]

    msg_text = (request.message or "").strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(msg_text) > 3000:
        raise HTTPException(status_code=400, detail="Message exceeds maximum length of 3000 characters")

    chat_id = request.chat_id or uuid.uuid4().hex
    existing = None

    if request.chat_id:
        existing = await conversations_collection.find_one({
            "chat_id": request.chat_id,
            "user_id": user_id,
            "is_deleted": False
        })

    if existing:
        messages = existing.get("messages", [])
        summary = existing.get("summary", "New Chat")
        rag_done = existing.get("rag_done", False)
        rag_homework_answers = existing.get("rag_homework_answers", [])
        is_assignment_chat = existing.get("is_assignment_chat", False)
    else:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        summary = "New Chat"
        rag_done = False
        rag_homework_answers = []
        is_assignment_chat = False

    # Check if this is first user message and RAG hasn't been done
    # Skip RAG for assignment chats - they have question-specific context already
    is_first_user_message = len([m for m in messages if m["role"] == "user"]) == 0
    
    if is_first_user_message and not rag_done and not is_assignment_chat:
        try:
            rag_results = await query_homework(msg_text)
            if rag_results:
                rag_homework_answers = rag_results
                logger.info(f"RAG query successful for chat {chat_id}")
        except Exception as e:
            logger.warning(f"ChromaDB query failed: {e}")
        rag_done = True

    # Append user message (with metadata only for assignment chats)
    if is_assignment_chat:
        inter_turn_response_ms = None
        if messages and messages[-1].get("role") == "assistant":
            prev_assistant_ts = parse_iso_timestamp(messages[-1].get("timestamp"))
            if prev_assistant_ts:
                inter_turn_response_ms = int((now_utc() - prev_assistant_ts).total_seconds() * 1000)

        user_turn_index = len([m for m in messages if m.get("role") == "user"]) + 1
        messages.append(create_message("user", msg_text, {
            "user_turn_index": user_turn_index,
            "inter_turn_response_ms": inter_turn_response_ms,
            "lexical_richness": lexical_richness(msg_text),
        }))
    else:
        messages.append({"role": "user", "content": msg_text})

    # Update SYSTEM_PROMPT if RAG answers exist (only for non-assignment chats)
    # Assignment chats already have their question-specific system prompt
    if rag_homework_answers and not is_assignment_chat:
        SYSTEM_PROMPT_WITH_RAG = general_prompt_with_reference(rag_homework_answers)
        messages[0] = {"role": "system", "content": SYSTEM_PROMPT_WITH_RAG}
        logger.info(
            f"chunk_ids={[r['chunk_id'] for r in rag_homework_answers]}"
        )
    elif not is_assignment_chat:
        # Only update system prompt for non-assignment chats
        messages[0] = {"role": "system", "content": SYSTEM_PROMPT}
    elif messages and messages[0].get("role") == "system":
        # Assignment chats keep their question details but always use the current tutor rules,
        # so rule changes also reach chats started before the change.
        messages[0] = {**messages[0], "content": refresh_assignment_rules(messages[0].get("content", ""))}

    # Strip metadata for OpenAI API call (only send role and content).
    # Writing-pad drawings ("![...](/figures/<id>)") are sent to the model as real images.
    messages_for_api = [{"role": m["role"], "content": m["content"]} for m in messages]
    messages_for_api = await attach_drawings_for_model(messages_for_api)
    if is_assignment_chat:
        # Pin the newest answer so the check uses it, not an earlier answer from the history.
        messages_for_api.insert(len(messages_for_api) - 1, latest_answer_note(msg_text))
    
    # Use different model based on chat type
    selected_model = ASSIGNMENT_MODEL_ID if is_assignment_chat else MODEL_ID
    if newest_has_drawing(messages_for_api):
        selected_model = DRAWING_MODEL_ID
    logger.warning(f"[DRAWINGS] model={selected_model}")
    
    try:
        # Some assignment models (e.g., gpt-5-mini) don't support temperature parameter
        create_kwargs = {
            "model": selected_model,
            "messages": messages_for_api
        }
        if selected_model not in (ASSIGNMENT_MODEL_ID, DRAWING_MODEL_ID):  # Only add temperature for non-assignment models
            create_kwargs["temperature"] = 0.7
        
        resp = await client.chat.completions.create(**create_kwargs)
        reply = resp.choices[0].message.content or ""
        # The tutor checks the student's work in a private <check> block first; students never see it.
        reply, tutor_check = split_check(reply)
        if is_assignment_chat and not tutor_check:
            # The model skipped its private check: ask once more, so every reply is checked.
            retry = await client.chat.completions.create(**{**create_kwargs, "messages": messages_for_api + [{"role": "system", "content": CHECK_REMINDER}]})
            retry_reply, retry_check = split_check(retry.choices[0].message.content or "")
            if retry_check and retry_reply:
                reply, tutor_check = retry_reply, retry_check
        rtype = request_type(tutor_check)
        if is_assignment_chat and is_false_refusal(rtype, reply):
            # The check said this is a learning request, but the reply refused it: try once more.
            retry = await client.chat.completions.create(**{**create_kwargs, "messages": messages_for_api + [{"role": "system", "content": FALSE_REFUSAL_NOTE}]})
            retry_reply, retry_check = split_check(retry.choices[0].message.content or "")
            if retry_reply:
                reply, tutor_check = retry_reply, retry_check or tutor_check
                logger.warning(f"[TUTOR] fixed a false refusal in chat={chat_id}")
        guard_rewrote = False
        if needs_guard(tutor_check):
            # A part is wrong: make sure the reply doesn't reveal the correct value for it.
            guarded = await client.chat.completions.create(**{**create_kwargs, "messages": guard_messages(reply, tutor_check)})
            new_reply = (guarded.choices[0].message.content or "").strip()
            if new_reply:
                guard_rewrote = new_reply != reply.strip()
                reply = new_reply
        logger.warning(f"[TUTOR] rules={RULES_VERSION} chat={chat_id} type={request_type(tutor_check)} check={'yes' if tutor_check else 'no'} wrong_parts={needs_guard(tutor_check)} guard_rewrote={guard_rewrote}")
    except Exception as e:
        logger.error(f"OpenAI chat error for model {selected_model}: {e}")
        raise HTTPException(status_code=500, detail="LLM error")

    # Append assistant message (with metadata only for assignment chats)
    if is_assignment_chat:
        messages.append(create_message("assistant", reply, {"tutor_check": tutor_check, "guard_rewrote": guard_rewrote} if tutor_check else None))
    else:
        messages.append({"role": "assistant", "content": reply})

    if not summary or summary == "" or summary == "New Chat":
        summary = await summarize_title(msg_text)

    conversation_doc = {
        "chat_id": chat_id,
        "user_id": user_id,
        "messages": messages,
        "summary": summary,
        "created_at": existing.get("created_at") if existing else now_utc(),
        "updated_at": now_utc(),
        "is_deleted": existing.get("is_deleted", False) if existing else False,
        "is_assignment_chat": existing.get("is_assignment_chat", False) if existing else False,
        "assignment_id": existing.get("assignment_id") if existing else None,
        "question_id": existing.get("question_id") if existing else None,
        "rag_homework_answers": rag_homework_answers,
        "rag_done": rag_done
    }

    await conversations_collection.replace_one(
        {"chat_id": chat_id, "user_id": user_id},
        conversation_doc,
        upsert=True
    )

    return {
        "response": reply,
        "chat_id": chat_id,
        "messages": messages,
        "summary": summary
    }