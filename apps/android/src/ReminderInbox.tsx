import { SnoozeControl } from "../../../shared/reminders/SnoozeControl";
import { useEffect, useRef, useState } from "react";
import { apiFetch } from "./api/auth";
import { subscribeThreadEvents } from "./api/chat";

type Reminder = {
  id: string;
  title: string;
  status: "pending" | "alerting" | "failed";
  event_type: string;
  scheduled_at?: string | null;
};

export default function ReminderInbox() {
  const [reminders, setReminders] = useState<Reminder[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [loading, setLoading] = useState(true);

  const [category, setCategory] = useState<"pending" | "failed">("pending");
  const activeCategory = useRef(category);
  const generation = useRef(0);

  async function refresh() {
    const id = ++generation.current;
    const cat = activeCategory.current;
    setLoading(true);
    try {
      const response = await apiFetch(`notifications?category=${cat}&event_type=reminder_created`);
      if (!response.ok) throw new Error("无法加载提醒。");
      const entries: Reminder[] = await response.json();
      if (id !== generation.current) return;
      setReminders(entries.filter(item => item.event_type === "reminder_created" && (
        cat === "failed" ? item.status === "failed" : item.status === "pending" || item.status === "alerting"
      )));
      setError("");
    } catch (failure) {
      if (id === generation.current) setError(failure instanceof Error ? failure.message : "无法加载提醒。");
    } finally {
      if (id === generation.current) setLoading(false);
    }
  }

  useEffect(() => {
    const update = () => void refresh();
    update();
    window.addEventListener("aiive:resume", update);
    const unsubscribe = subscribeThreadEvents("__global__", () => {}, event => {
      if (event.type === "notification") update();
    });
    return () => {
      generation.current++;
      unsubscribe();
      window.removeEventListener("aiive:resume", update);
    };
  }, []);

  async function update(reminder: Reminder, action: "confirm" | "snooze" | "cancel", delayMinutes?: number) {
    setBusy(reminder.id);
    setActionError("");
    try {
      const path = `notifications/${encodeURIComponent(reminder.id)}`;
      const response = await apiFetch(action === "cancel" ? path : `${path}/reminder`, action === "cancel"
        ? { method: "DELETE" }
        : {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action, delay_minutes: delayMinutes }),
          });
      if (response.status === 404 || response.status === 409) {
        setActionError("提醒状态已变化，请查看最新列表。");
      } else if (!response.ok) {
        throw new Error(`提醒操作失败 HTTP ${response.status}`);
      }
      await refresh();
    } catch (failure) {
      setActionError(failure instanceof Error ? failure.message : "提醒操作失败。");
    } finally {
      setBusy("");
    }
  }

  return <main className="mobile-work">
    <header className="mobile-work-header">
      <h1>提醒</h1>
      <button disabled={loading} onClick={() => void refresh()}>刷新</button>
    </header>
    <div className="mobile-buckets" role="group" aria-label="提醒分类">
      {(["pending", "failed"] as const).map(cat => <button key={cat} aria-pressed={category === cat}
        onClick={() => {
          if (activeCategory.current === cat) return;
          activeCategory.current = cat;
          setCategory(cat);
          setReminders([]);
          setActionError("");
          setError("");
          void refresh();
        }}>{cat === "failed" ? "投递失败" : "待处理"}</button>)}
    </div>
    {actionError && <p role="alert">{actionError}</p>}
    {error && <p role="alert">{error}</p>}
    {loading && !reminders.length && <p>正在加载提醒…</p>}
    {!loading && !error && !reminders.length && <p>{category === "failed" ? "没有投递失败的提醒。" : "没有待处理的提醒。"}</p>}
    {reminders.map(reminder => <article className="mobile-attention" key={reminder.id}>
      <h2>{reminder.title}</h2>
      <p>{{ alerting: "已到期", pending: "待提醒", failed: "投递失败" }[reminder.status]}{reminder.scheduled_at && ` · ${new Date(reminder.scheduled_at).toLocaleString()}`}</p>
      <div className="mobile-actions">
        {(reminder.status === "alerting" || reminder.status === "failed") && <>
          {reminder.status === "alerting" && <button disabled={Boolean(busy)} onClick={() => void update(reminder, "confirm")}>确认完成</button>}
          <SnoozeControl disabled={Boolean(busy)} onSnooze={minutes => update(reminder, "snooze", minutes)} />
        </>}
        <button disabled={Boolean(busy)} onClick={() => void update(reminder, "cancel")}>{reminder.status === "failed" ? "移除" : "取消提醒"}</button>
      </div>
    </article>)}
  </main>;
}
