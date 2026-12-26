import { SnoozeControl } from "../../../shared/reminders/SnoozeControl";
/**
 * 通知页面
 * - 展示系统通知列表（提醒类通知为主）
 * - 支持移除通知并取消仍在等待的关联提醒
 * - 通知状态包括：待提醒、提醒中、已确认、已延时
 */

import { apiFetch } from "../api/client";
import { useEffect, useRef, useState } from "react";
import { useNotificationListener } from "../hooks/useNotificationSocket";

/** 通知数据结构 */
interface Notif {
  id: string;
  title: string;
  message: string;
  event_type: string;
  status: string;
  thread_id: string;
  agent_task_id?: string | null;
  created_at: string;
  scheduled_at?: string | null;
}

/** 通知状态中文标签映射 */
const STATUS_LABELS: Record<string, string> = {
  pending: "待提醒",
  failed: "投递失败",
  alerting: "提醒中",
  confirmed: "已确认",
  snoozed: "已延时",
  cancelled: "已取消",
};
/** 通知状态对应颜色样式 */
const STATUS_COLORS: Record<string, string> = {
  failed: "bg-danger-soft text-danger-text",
  pending: "bg-warning-soft text-warning-text",
  alerting: "bg-danger-soft text-danger-text",
  confirmed: "bg-success-soft text-success-text",
  snoozed: "bg-surface-muted text-muted",
  cancelled: "bg-surface-muted text-faint",
};

/**
 * 通知页面组件
 */
export default function NotificationsPage({ onOpenWork }: { onOpenWork: (taskId: string) => void }) {
  const [notifs, setNotifs] = useState<Notif[]>([]);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [category, setCategory] = useState<"pending" | "done" | "failed">("pending");
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const activeCategory = useRef(category);
  const refreshSeqRef = useRef(0);

  const refresh = async () => {
    const seq = ++refreshSeqRef.current;
    setLoading(true);
    setLoadError(null);
    try {
      const response = await apiFetch(`api/notifications?category=${activeCategory.current}`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data: Notif[] = await response.json();
      if (seq === refreshSeqRef.current) setNotifs(data);
    } catch (error) {
      if (seq === refreshSeqRef.current) setLoadError(error instanceof Error ? error.message : "加载失败");
    } finally {
      if (seq === refreshSeqRef.current) setLoading(false);
    }
  };

  useEffect(() => {
    void refresh();
    return () => { refreshSeqRef.current++; };
  }, []);

  useNotificationListener(() => void refresh());

  const switchCategory = (cat: "pending" | "done" | "failed") => {
    if (activeCategory.current === cat) return;
    activeCategory.current = cat;
    setCategory(cat);
    setNotifs([]);
    setActionError(null);
    void refresh();
  };

  const handleDelete = async (n: Notif) => {
    setBusyId(n.id);
    setActionError(null);
    try {
      const res = await apiFetch(`api/notifications/${n.id}`, { method: "DELETE" });
      if (!res.ok && res.status !== 404) throw new Error(`移除失败 HTTP ${res.status}`);
      setNotifs(prev => prev.filter(item => item.id !== n.id));
      await refresh();
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "移除失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleReminder = async (n: Notif, action: "confirm" | "snooze", delayMinutes?: number) => {
    setBusyId(n.id);
    setActionError(null);
    try {
      const response = await apiFetch(`api/notifications/${encodeURIComponent(n.id)}/reminder`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, delay_minutes: delayMinutes }),
      });
      if (response.status === 404 || response.status === 409) {
        setActionError("提醒状态已变化，请查看最新列表。");
      } else if (!response.ok) {
        throw new Error(`提醒操作失败 HTTP ${response.status}`);
      }
      await refresh();
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "提醒操作失败");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div>
      <div className="flex flex-wrap items-center gap-3 mb-4">
        <h2 className="text-2xl font-semibold tracking-tight text-title">通知</h2>
        {/* 分类切换 */}
        <div className="flex gap-1 bg-surface-muted rounded-lg p-0.5">
          {(["pending", "failed", "done"] as const).map(cat => (
            <button key={cat} aria-pressed={category === cat} onClick={() => switchCategory(cat)}
              className={`px-3 py-1 text-xs rounded-md transition-all ${category === cat
                ? "bg-surface text-content shadow-sm font-medium" : "text-muted hover:text-title"}`}>
              {{ pending: "未执行", failed: "投递失败", done: "已执行" }[cat]}
            </button>
          ))}
        </div>
      </div>
      {actionError && <p role="alert" className="text-danger-text text-sm">{actionError}</p>}
      {loadError && (
        <div className="text-center text-danger-text text-xs py-2 mb-2 bg-danger-soft rounded-lg">
          {loadError} <button className="underline" onClick={() => void refresh()}>重试</button>
        </div>
      )}
      {loading && !notifs.length && <p role="status" className="text-center text-faint py-12">正在加载通知…</p>}
      {!loading && notifs.length === 0 && !loadError && (
        <div className="text-center text-faint text-sm py-12">暂无通知</div>
      )}
      <div className="flex flex-col gap-2">
        {notifs.map((n) => (
          <div key={n.id} className="bg-surface border border-divider rounded-lg p-3 shadow-sm">
            {/* 通知标题和状态标签 */}
            <div className="flex items-center gap-2">
              <div className="text-sm font-medium text-content">{n.title}</div>
              {n.status && (
                <span className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${STATUS_COLORS[n.status] || "bg-surface-muted text-muted"}`}>
                  {n.status === "pending" && n.event_type !== "reminder_created" ? "待处理" : STATUS_LABELS[n.status] || n.status}
                </span>
              )}
              {n.event_type === "reminder_created" && (
                <span className="text-[10px] px-1.5 py-0.5 rounded bg-primary-soft text-primary-hover font-medium">提醒</span>
              )}
            </div>
            {/* 通知内容 */}
            {n.message && n.message !== n.title && <div className="text-xs text-muted mt-1">{n.message}</div>}
            {/* 创建时间和删除按钮 */}
            <div className="flex flex-wrap items-center justify-between gap-2 mt-2">
              <div className="text-[10px] text-faint font-mono">{new Date(n.scheduled_at || n.created_at).toLocaleString()}</div>
              {n.agent_task_id && (
                <button className="text-xs text-primary underline" onClick={() => n.agent_task_id && onOpenWork(n.agent_task_id)}>
                  打开任务
                </button>
              )}
              {n.event_type === "reminder_created" && (n.status === "alerting" || n.status === "failed") && (
                <div className="flex flex-wrap items-center gap-2">
                  {n.status === "alerting" && <button disabled={busyId !== null} onClick={() => void handleReminder(n, "confirm")}>确认完成</button>}
                  <SnoozeControl disabled={busyId !== null} onSnooze={minutes => handleReminder(n, "snooze", minutes)} />
                </div>
              )}
              <button
                disabled={busyId !== null}
                onClick={() => handleDelete(n)}
                className="text-xs px-2.5 py-1 rounded bg-danger text-on-primary disabled:opacity-50 hover:bg-danger-hover transition-colors"
              >
                {busyId === n.id ? "…" : n.event_type === "reminder_created" && n.status === "pending" ? "取消提醒" : "移除"}
              </button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
