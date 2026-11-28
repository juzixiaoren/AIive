import { useState } from "react";
import type { WorkClient } from "./client";
import { errorMessage, type WorkView } from "./types";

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
    {cursor && <button type="button" disabled={busy} onClick={() => void readMore()}>
      {busy ? "正在读取…" : "继续阅读报告"}
    </button>}
    {error && <p role="alert">{error}</p>}
    {report.unresolved?.map(item => <p key={item}>待处理 · {item}</p>)}
    {report.risks?.map(item => <p key={item}>风险 · {item}</p>)}
  </article>;
}
