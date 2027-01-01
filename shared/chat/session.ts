/** 服务端线程执行状态；Web 与 Android 共用。 */
export interface ExecutionStatus {
  thread_id: string;
  state: "idle" | "running" | "busy";
  cancellable: boolean;
  interrupting: boolean;
  owner_kind: string | null;
  active_turn: {
    turn_record_id: string | null;
    source?: string;
    turn_id: string | null;
    started_at: string | null;
    cancel_requested_at: string | null;
  } | null;
}

export type ChatState = ExecutionStatus["state"] | "reporting" | "waiting" | "sending";

export function chatState(status: ExecutionStatus): ChatState {
  return status.state === "running" && status.active_turn?.source === "runtime_event"
    ? "reporting" : status.state;
}

export function statusText(state: ChatState, remote: boolean): string {
  switch (state) {
    case "reporting": return "正在汇报后台结果，可以继续发送";
    case "waiting": return "正在等待后台汇报结束…";
    case "sending": return "正在发送…";
    case "busy": return "后台任务处理中，请稍候…";
    case "running": return remote ? "Agent 正在其他设备回复…" : "Agent 正在回复…";
    case "idle": return "";
  }
}
