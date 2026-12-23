"""Payloads of the messages and native session of a thread T3 Code did not run itself, as its importer writes them."""

from t3cc.t3.events import ThreadEvent
from t3cc.t3.repo import provider_thread_id
from t3cc.transcripts import Message

IMPORT_EVENT_PREFIX = "agent-session-import:v2"


def message_events(thread_id: str, index: int, message: Message) -> list[ThreadEvent]:
    suffix = f"{index:06d}"
    message_id = f"{thread_id}:{suffix}"
    turn_item_id = f"{IMPORT_EVENT_PREFIX}:turn-item:{thread_id}:{suffix}"
    at = message.created_at
    turn_item: dict = {
        "id": turn_item_id,
        "threadId": thread_id,
        "runId": None,
        "nodeId": None,
        "providerThreadId": None,
        "providerTurnId": None,
        "nativeItemRef": None,
        "parentItemId": None,
        "ordinal": index + 1,
        "status": "completed",
        "title": None,
        "startedAt": at,
        "completedAt": at,
        "updatedAt": at,
    }
    if message.role == "user":
        turn_item |= {
            "createdBy": "user",
            "creationSource": "server",
            "type": "user_message",
            "messageId": message_id,
            "inputIntent": "turn_start",
            "text": message.text,
            "attachments": [],
        }
    else:
        turn_item |= {"type": "assistant_message", "messageId": message_id, "text": message.text, "streaming": False}
    conversation_message = {
        "createdBy": "user" if message.role == "user" else "agent",
        "creationSource": "server",
        "id": message_id,
        "threadId": thread_id,
        "runId": None,
        "nodeId": None,
        "role": message.role,
        "text": message.text,
        "attachments": [],
        "streaming": False,
        "createdAt": at,
        "updatedAt": at,
    }
    return [
        ThreadEvent(f"{IMPORT_EVENT_PREFIX}:message:{thread_id}:{suffix}", "message.updated", at, conversation_message),
        ThreadEvent(turn_item_id, "turn-item.updated", at, turn_item),
    ]


def native_thread(thread_id: str, provider: str, session_id: str, created_at: str, updated_at: str) -> dict:
    return {
        "id": provider_thread_id(provider, provider, session_id),
        "driver": provider,
        "providerInstanceId": provider,
        "providerSessionId": None,
        "appThreadId": thread_id,
        "ownerNodeId": None,
        "nativeThreadRef": {"driver": provider, "nativeId": session_id, "strength": "strong"},
        "nativeConversationHeadRef": None,
        "status": "idle",
        "firstRunOrdinal": None,
        "lastRunOrdinal": None,
        "handoffIds": [],
        "forkedFrom": None,
        "pendingBackgroundTasks": [],
        "createdAt": created_at,
        "updatedAt": updated_at,
    }
