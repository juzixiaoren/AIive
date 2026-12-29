import type { ToolExecutionDTO } from "./history";

/** 单条工具调用的展示模型，状态随流推进并保留无法确认的真实终态 */
export interface ToolCallItem {
  id: string;
  before?: string;
  name: string;
  params: Record<string, unknown>;
  status: "pending" | "completed" | "failed" | "execution_unknown" | "cancelled";
  result?: string;
}

/** 将后端及历史兼容状态收敛为 UI 状态；未识别状态不得声明完成。 */
export function normalizeToolCallStatus(status?: string): ToolCallItem["status"] {
  switch (status) {
    case "completed":
    case "committed":
    case "succeeded":
      return "completed";
    case "failed":
    case "error":
    case "execution_failed":
      return "failed";
    case "pending":
    case "pending_approval":
      return "pending";
    case "cancelled":
    case "preempted":
      return "cancelled";
    case "queued":
    case "running":
    case "execution_unknown":
    case "interrupted_unknown":
    case "unknown":
    default:
      return "execution_unknown";
  }
}

type Turn = { content: string; toolCalls?: ToolCallItem[] };

function resultText(value: unknown) {
  return value == null ? undefined : typeof value === "string" ? value : JSON.stringify(value);
}

// content is always the trailing text segment. Freeze it just once when a call starts.
export function startTool<T extends Turn>(turn: T, id: string, name: string, params: Record<string, unknown>): T {
  const calls = turn.toolCalls ?? [];
  if (id && calls.some(call => call.id === id)) return turn;
  const step: ToolCallItem = {
    id: id || "stream-" + calls.length, name, params: params ?? {}, before: turn.content, status: "pending",
  };
  return { ...turn, content: "", toolCalls: [...calls, step] };
}

export function endTool<T extends Turn>(turn: T, id: string, name: string, result: unknown, status?: string): T {
  const calls = turn.toolCalls ?? [];
  const index = calls.findIndex(call => id ? call.id === id : call.status === "pending" && call.name === name);
  if (index < 0) {
    const started = startTool(turn, id, name, {});
    return endTool(started, id, name, result, status);
  }
  const next = calls.slice();
  next[index] = { ...next[index], result: resultText(result), status: normalizeToolCallStatus(status) };
  return { ...turn, toolCalls: next };
}

// Final calls define presentation order. Parallel results can arrive in any order.
export function toolItems(calls: ToolExecutionDTO[] = [], results: ToolExecutionDTO[] = [], live: ToolCallItem[] = []): ToolCallItem[] {
  const completed = new Map(results.filter(item => item.tool_call_id).map(item => [item.tool_call_id, item]));
  const prior = new Map(live.map(item => [item.id, item]));
  const ordered = calls.length ? calls : results;
  if (!ordered.length) return live.map(item => item.status === "pending" ? { ...item, status: "execution_unknown" } : item);
  return ordered.map((call, index) => {
    const id = call.tool_call_id || "stream-" + index;
    const result = completed.get(id);
    const previous = prior.get(id);
    return {
      id, name: call.name,
      params: call.params ?? previous?.params ?? {},
      before: call.before ?? previous?.before,
      status: normalizeToolCallStatus(result?.status ?? call.status ?? previous?.status),
      result: resultText(result?.result ?? call.result) ?? previous?.result,
    };
  });
}
