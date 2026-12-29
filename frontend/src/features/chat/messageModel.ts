import type { ThreadHistoryMessage } from "../../../../shared/chat/history";
import { toolItems, normalizeToolCallStatus } from "../../../../shared/chat/turn";
import type { Message } from "./types";

export function historyMessage(message: ThreadHistoryMessage, threadId: string): Message {
  return {
    id: message.event_id || genMessageId(),
    role: message.role === "user" ? "user" : "agent",
    content: message.content,
    attachments: message.attachments,
    traceId: message.trace_id || "",
    threadId,
    actionCards: message.action_cards || [],
    toolCalls: toolItems(message.tool_calls),
  };
}

export { normalizeToolCallStatus };

/** 生成消息唯一标识，作为稳定的 React 列表 key，避免头部插入更早消息时整体重挂载 */
export function genMessageId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `m-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
}
