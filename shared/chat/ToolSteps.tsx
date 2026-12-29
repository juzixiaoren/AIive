import { useState, type ReactNode } from "react";
import { toolLabel } from "../toolLabels";
import type { ToolCallItem } from "./turn";
import "./ToolSteps.css";

const status = {
  pending: "进行中", completed: "完成", failed: "失败", cancelled: "已取消", execution_unknown: "结果待确认",
};

function Step({ call }: { call: ToolCallItem }) {
  const [open, setOpen] = useState(false);
  const path = call.params?.path;
  const file = typeof path === "string" ? path.split(/[\\/]/).pop() : "";
  return (
    <div className="tool-step" data-status={call.status}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
          <path d="m6 3.5 4.5 4.5L6 12.5" />
        </svg>
        <span>{toolLabel(call.name)}</span>
        {file && <code>{file}</code>}
        <small>{status[call.status]}</small>
      </button>
      {open && (
        <div className="tool-step-body">
          <strong>{call.name}</strong>
          {Object.keys(call.params ?? {}).length > 0 && <pre>{JSON.stringify(call.params, null, 2)}</pre>}
          {call.result != null && <><strong>返回结果</strong><pre>{call.result}</pre></>}
        </div>
      )}
    </div>
  );
}

export function ToolSteps({ calls, renderText }: {
  calls?: ToolCallItem[];
  renderText: (text: string) => ReactNode;
}) {
  return calls?.map(call => (
    <div key={call.id} className="turn-step">
      {call.before && renderText(call.before)}
      <Step call={call} />
    </div>
  )) ?? null;
}
