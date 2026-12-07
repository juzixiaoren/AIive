import { useState } from "react";
import type { WorkClient } from "./client";
import { errorMessage, type WorkView } from "./types";

const stopReasonText: Record<string, string> = {
  no_progress: "连续尝试未取得实质进展",
  deterministic_rejection: "相同操作在相同条件下重复被拒绝",
  unresolvable_blocker: "当前条件下存在无法解决的阻塞",
  context_capacity_unrecoverable: "模型上下文容量无法恢复",
  agent_validation_exhausted: "模型输出或工具参数校验纠错已耗尽",
};

export function WorkReport({ report, taskId, api, className }: {
  report: NonNullable<WorkView["task"]["report"]>;
  taskId: string;
  api: WorkClient;
  className: string;
}) {
  const [tail, setTail] = useState("");
  const [cursor, setCursor] = useState(report.next_cursor);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function readMore() {
    if (!cursor || busy) return;
    setBusy(true);
    setError("");
    try {
      const page = await api.reportPage(taskId, cursor);
      setTail(previous => previous + page.content);
      setCursor(page.next_cursor);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }
  return <article className={className}>
    <h3>工作报告</h3>
    <p style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{report.summary}{tail}</p>
    {report.stop_reason && <p role="status">停止原因 · {stopReasonText[report.stop_reason] ?? "任务已停止，详情见报告正文。"}</p>}
    {cursor && <button type="button" disabled={busy} onClick={() => void readMore()}>
      {busy ? "正在读取…" : "继续阅读报告"}
    </button>}
    {error && <p role="alert">{error}</p>}
    {report.unresolved?.map(item => <p key={item}>待处理 · {item}</p>)}
    {report.risks?.map(item => <p key={item}>风险 · {item}</p>)}
  </article>;
}
