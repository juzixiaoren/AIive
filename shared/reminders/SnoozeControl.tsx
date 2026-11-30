import { useState } from "react";
import "./snooze.css";

const MAX_DELAY_MINUTES = 365 * 24 * 60;

interface Props {
  disabled: boolean;
  onSnooze: (minutes: number) => Promise<void>;
}

export function SnoozeControl({ disabled, onSnooze }: Props) {
  const [editing, setEditing] = useState(false);
  const [amount, setAmount] = useState("5");
  const [unit, setUnit] = useState(1);
  const [sending, setSending] = useState(false);
  const busy = disabled || sending;

  async function submit(minutes: number) {
    if (busy || !Number.isInteger(minutes) || minutes < 1 || minutes > MAX_DELAY_MINUTES) return;
    setSending(true);
    try {
      await onSnooze(minutes);
    } finally {
      setSending(false);
    }
  }

  if (!editing) return (
    <div className="reminder-snooze">
      <button type="button" disabled={busy} onClick={() => void submit(5)}>5 分钟后提醒</button>
      <button type="button" disabled={busy} onClick={() => setEditing(true)}>自定义时间</button>
    </div>
  );

  return (
    <form className="reminder-snooze" aria-label="稍后提醒" onSubmit={event => {
      event.preventDefault();
      void submit(Number(amount) * unit);
    }}>
      <input aria-label="延后时长" type="number" inputMode="numeric" required autoFocus
        min={1} max={Math.floor(MAX_DELAY_MINUTES / unit)} step={1} disabled={busy}
        value={amount} onChange={event => setAmount(event.target.value)} />
      <select aria-label="时间单位" disabled={busy} value={unit} onChange={event => setUnit(Number(event.target.value))}>
        <option value={1}>分钟</option>
        <option value={60}>小时</option>
        <option value={1440}>天</option>
      </select>
      <button type="submit" disabled={busy}>设置提醒</button>
      <button type="button" disabled={busy} onClick={() => setEditing(false)}>返回</button>
    </form>
  );
}
