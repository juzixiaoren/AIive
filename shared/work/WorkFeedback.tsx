import { useState } from "react";
import type { WorkClient } from "./client";

const choices = [
  ["explicit_positive", "有帮助"],
  ["explicit_negative", "没帮助"],
  ["rework", "需要返工"],
] as const;

export function WorkFeedback({ api, id }: { api: WorkClient; id: string }) {
  const [selected, setSelected] = useState<string | null>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function update(kind?: (typeof choices)[number][0]) {
    setBusy(true);
    setError("");
    try {
      const result = await (kind ? api.feedback(id, kind) : api.experience(id));
      setSelected(result.feedback);
    } catch {
      setError(kind ? "保存失败，请重试。" : "暂时无法读取评价。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="flex flex-wrap items-center gap-2 py-2 text-xs" aria-busy={busy}>
      {selected === undefined ? (
        <button disabled={busy} onClick={() => void update()}>评价本次结果</button>
      ) : <>
        {choices.map(([kind, label]) => (
          <button key={kind} aria-pressed={kind === selected} disabled={busy || kind === selected}
            onClick={() => void update(kind)}>{label}</button>
        ))}
        <span role="status">{selected ? "已记录，可修改" : "仅记录反馈，继续工作请使用追问"}</span>
      </>}
      {error && <span role="alert">{error}</span>}
    </div>
  );
}
