import type { Attachment } from "../../../../shared/chat/attachments";
import type { ActionCard } from "../../api/chat";

import type { ToolCallItem } from "../../../../shared/chat/turn";
export type { ToolCallItem };

/** 消息数据结构 */
export interface Message {
  attachments?: Attachment[];
  /** 稳定唯一标识：后端历史取 event_id，本地消息取 crypto.randomUUID */
  id: string;
  role: "user" | "agent" | "action";
  content: string;
  traceId: string;
  threadId: string;
  actionCards?: ActionCard[];
  /** 结构化工具调用列表，替代原先扁平的 action 文本气泡 */
  toolCalls?: ToolCallItem[];
}
