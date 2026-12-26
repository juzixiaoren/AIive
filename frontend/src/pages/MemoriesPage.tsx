import { randomId } from "../../../shared/randomId";
/**
 * 记忆管理页面：展示数据库中的可见记忆，并调用真实生命周期 API。
 */
import { apiFetch } from "../api/client";
import { FormEvent, useEffect, useState } from "react";

type MemoryItem = {
  id: string;
  memory_type: string;
  lifecycle_state: string;
  validity_state: string;
  content: string;
  confidence: number;
  pinned: boolean;
  created_at: string;
  updated_at: string;
  scope_type: string;
  source_trace_id?: string | null;
};

const ACTION_LABELS = { sleep: "休眠", wake: "唤醒", archive: "归档", forget: "遗忘" };
type MemoryAction = keyof typeof ACTION_LABELS;

const STATE_LABELS: Record<string, string> = {
  active: "活跃",
  candidate: "候选",
  sleeping: "休眠",
  archived: "归档",
};

export default function MemoriesPage({ onInspectSource }: { onInspectSource: (id: string) => void }) {
  const [pages, setPages] = useState<Pick<MemoryItem, "id" | "updated_at">[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [query, setQuery] = useState("");
  const [pinnedOnly, setPinnedOnly] = useState(false);
  const [revision, setRevision] = useState(0);
  const [loadError, setLoadError] = useState("");
  const [state, setState] = useState("all");
  const [content, setContent] = useState("");
  const [memoryType, setMemoryType] = useState("fact");
  const [pinned, setPinned] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [actingId, setActingId] = useState("");
  const [error, setError] = useState("");
  const [actionStatus, setActionStatus] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError("");
    setMemories([]);
    const params = new URLSearchParams({ page_size: "25" });
    const cursor = pages[pages.length - 1];
    if (cursor) {
      params.set("before_time", cursor.updated_at);
      params.set("after_id", cursor.id);
    }
    if (query.trim()) params.set("q", query.trim());
    if (state !== "all") params.set("state", state);
    if (pinnedOnly) params.set("pinned_only", "true");
    const load = async () => {
      try {
        const response = await apiFetch(`api/memories?${params}`, { signal: controller.signal });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const result = await response.json() as { items: MemoryItem[]; has_more: boolean };
        if (!controller.signal.aborted) {
          setMemories(result.items);
          setHasMore(result.has_more);
        }
      } catch (err) {
        if (!controller.signal.aborted) setLoadError(`加载记忆失败：${err instanceof Error ? err.message : "未知错误"}`);
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    const timer = window.setTimeout(() => void load(), query.trim() ? 180 : 0);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [query, state, pinnedOnly, revision, pages]);

  const createMemory = async (event: FormEvent) => {
    event.preventDefault();
    if (!content.trim()) return;
    setActionStatus("");
    setSaving(true);
    setError("");
    try {
      const response = await apiFetch("api/memories", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": randomId(),
        },
        body: JSON.stringify({ content: content.trim(), memory_type: memoryType, pinned }),
      });
      const payload = await response.json().catch(() => ({})) as {
        ok?: boolean;
        outcome?: string;
        reason?: string;
        detail?: unknown;
      };
      if (!response.ok || !payload.ok) {
        // FastAPI 请求体校验失败时 detail 是对象数组，直接放进 Error 会显示 [object Object]
        const detail = typeof payload.detail === "string"
          ? payload.detail
          : payload.detail !== undefined ? JSON.stringify(payload.detail) : "";
        throw new Error(detail || payload.reason || `记忆未写入: ${payload.outcome || `HTTP ${response.status}`}`);
      }
      setContent("");
      setPinned(false);
      setPages([]);
      setRevision(value => value + 1);
    } catch (err) {
      setError(`创建记忆失败: ${err instanceof Error ? err.message : "未知错误"}`);
    } finally {
      setSaving(false);
    }
  };

  const runAction = async (memory: MemoryItem, action: MemoryAction) => {
    const actionLabel = ACTION_LABELS[action];
    if (action !== "wake" && !window.confirm(`确认${actionLabel}这条记忆？`)) return;
    setActingId(memory.id);
    setActionStatus("");
    setError("");
    try {
      const response = await apiFetch(`api/memories/${memory.id}/${action}`, {
        method: "POST",
        headers: action === "forget" ? { "Content-Type": "application/json" } : undefined,
        body: action === "forget" ? JSON.stringify({ reason: "用户从记忆管理页面请求遗忘" }) : undefined,
      });
      const result = await response.json() as { ok?: boolean; reason?: string; detail?: unknown };
      if (!response.ok || !result.ok) {
        if (response.ok) setRevision(value => value + 1);
        const detail = typeof result.detail === "string"
          ? result.detail
          : result.detail !== undefined ? JSON.stringify(result.detail) : "";
        throw new Error(detail || result.reason || `HTTP ${response.status}`);
      }
      setActionStatus(action === "wake" ? "记忆已唤醒，可在「活跃」中查看。" : `记忆已${actionLabel}。`);
      setPages([]);
      setRevision(value => value + 1);
    } catch (err) {
      setError(`${actionLabel}记忆失败: ${err instanceof Error ? err.message : "未知错误"}`);
    } finally {
      setActingId("");
    }
  };

  return (
    <div className="space-y-5">
      <div>
        <h2 className="text-2xl font-semibold tracking-tight text-title">记忆</h2>
        <p className="text-xs text-faint mt-1">按内容或记忆类型搜索，按更新时间从新到旧排列。</p>
      </div>

      <form onSubmit={createMemory} className="bg-surface border border-divider rounded-xl p-4 shadow-sm space-y-3">
        <textarea
          value={content}
          onChange={event => setContent(event.target.value)}
          placeholder="写入一条明确、可长期使用的记忆"
          rows={3}
          className="w-full rounded-lg border border-divider bg-background px-3 py-2 text-sm text-content focus:outline-none focus:ring-2 focus:ring-primary-ring"
        />
        <div className="flex flex-wrap items-center gap-3">
          <select value={memoryType} onChange={event => setMemoryType(event.target.value)} className="rounded-lg border border-divider bg-surface px-3 py-2 text-sm text-content">
            <option value="fact">事实</option>
            <option value="preference">偏好</option>
            <option value="instruction">指令</option>
            <option value="episodic">经历</option>
          </select>
          <label className="inline-flex items-center gap-2 text-sm text-muted">
            <input type="checkbox" checked={pinned} onChange={event => setPinned(event.target.checked)} />
            固定保留
          </label>
          <button type="submit" disabled={saving || !content.trim()} className="ml-auto px-4 py-2 rounded-lg bg-primary text-on-primary text-sm font-medium disabled:opacity-40">
            {saving ? "写入中…" : "写入记忆"}
          </button>
        </div>
      </form>

      <div className="flex flex-wrap items-center gap-3">
        <input value={query} onChange={event => { setPages([]); setQuery(event.target.value); }} aria-label="搜索记忆" placeholder="搜索记忆内容或类型" className="flex-1 rounded-lg border border-divider bg-surface px-3 py-2 text-sm text-content" />
        <select value={state} onChange={event => { setPages([]); setState(event.target.value); }} className="rounded-lg border border-divider bg-surface px-3 py-2 text-sm text-content">
          <option value="all">全部状态</option>
          <option value="candidate">候选</option>
          <option value="active">活跃</option>
          <option value="sleeping">休眠</option>
          <option value="archived">归档</option>
        </select>
        <label className="inline-flex items-center gap-2 text-sm text-muted">
          <input type="checkbox" checked={pinnedOnly} onChange={event => { setPages([]); setPinnedOnly(event.target.checked); }} />
          只看固定
        </label>
      </div>

      {actionStatus && <p role="status" className="text-sm text-muted">{actionStatus}</p>}
      {error && <div role="alert" className="bg-danger-soft border border-danger-border text-danger-text rounded-lg px-3 py-2 text-sm">{error}</div>}
      {loadError && <p role="alert" className="text-sm text-danger-text">{loadError} <button className="underline" onClick={() => setRevision(value => value + 1)}>重试</button></p>}
      {loading && <div className="text-center text-faint py-10">正在加载记忆…</div>}
      {!loading && !loadError && memories.length === 0 && <div className="text-center text-faint py-10">没有匹配的可见记忆</div>}

      {(pages.length > 0 || hasMore) && (
        <nav aria-label="记忆分页" className="flex items-center justify-end gap-4 text-xs text-muted">
          <button className="py-2 disabled:opacity-40" disabled={loading || !pages.length} onClick={() => setPages(pages.slice(0, -1))}>上一页</button>
          <span>第 {pages.length + 1} 页</span>
          <button className="py-2 disabled:opacity-40" disabled={loading || !hasMore || !memories.length} onClick={() => {
            const { id, updated_at } = memories[memories.length - 1];
            setPages([...pages, { id, updated_at }]);
          }}>下一页</button>
        </nav>
      )}
      <div className="space-y-3">
        {memories.map(memory => (
          <article key={memory.id} aria-busy={actingId === memory.id} className="bg-surface border border-divider rounded-xl p-4 shadow-sm">
            <div className="flex flex-wrap items-center gap-2 mb-2">
              <span className="text-[11px] px-2 py-0.5 rounded-full bg-primary-soft text-primary-hover border border-primary-border">{memory.memory_type}</span>
              <span className="text-[11px] px-2 py-0.5 rounded-full bg-surface-muted text-code border border-divider">{STATE_LABELS[memory.lifecycle_state] || memory.lifecycle_state}</span>
              <span className="text-xs text-faint">{memory.scope_type} · {new Date(memory.updated_at).toLocaleDateString()}</span>
              {memory.source_trace_id && <button className="text-xs text-primary-hover hover:underline" onClick={() => onInspectSource(memory.source_trace_id!)}>查看来源</button>}
              {memory.pinned && <span className="text-[11px] px-2 py-0.5 rounded-full bg-warning-soft text-warning-text border border-warning-border">固定</span>}
              <span className="ml-auto text-[11px] text-faint font-mono">{memory.id.slice(0, 8)}</span>
            </div>
            <p className="text-sm text-content whitespace-pre-wrap break-words">{memory.content}</p>
            <div className="flex flex-wrap items-center gap-2 mt-3">
              {memory.lifecycle_state === "active" && <button disabled={Boolean(actingId)} onClick={() => runAction(memory, "sleep")} className="text-xs px-3 py-1.5 rounded-lg border border-divider text-muted hover:text-title disabled:opacity-40">休眠</button>}
              {memory.lifecycle_state === "sleeping" && memory.validity_state === "valid" && <button disabled={Boolean(actingId)} onClick={() => runAction(memory, "wake")} className="text-xs px-3 py-1.5 rounded-lg border border-primary-border text-primary-hover hover:bg-primary-soft disabled:opacity-40">唤醒</button>}
              {memory.lifecycle_state !== "archived" && <button disabled={Boolean(actingId)} onClick={() => runAction(memory, "archive")} className="text-xs px-3 py-1.5 rounded-lg border border-warning-border text-warning-text hover:bg-warning-soft disabled:opacity-40">归档</button>}
              <button disabled={Boolean(actingId)} onClick={() => runAction(memory, "forget")} className="text-xs px-3 py-1.5 rounded-lg border border-danger-border text-danger-text hover:bg-danger-soft disabled:opacity-40">遗忘</button>
              <span className="ml-auto text-[11px] text-faint">置信度 {(memory.confidence * 100).toFixed(0)}%</span>
            </div>
          </article>
        ))}
      </div>
    </div>
  );
}
