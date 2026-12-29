import type { TimelineEvent, WorkView } from "./types";

interface Activity {
  name?: string;
  events: TimelineEvent[];
}

export function activityRows(events: TimelineEvent[], actions: WorkView["actions"]) {
  const names = new Map(actions.map(action => [action.id, action.capability_id]));
  const rows = new Map<string, Activity>();
  for (const event of events) {
    if (event.event_type === "run_started") continue;
    const id = event.event_type.startsWith("action_") && event.event_type !== "action_reconciled_by_user"
      ? event.action_id : undefined;
    const key = id || event.id;
    const row = rows.get(key);
    if (row) row.events.push(event);
    else rows.set(key, { name: id ? names.get(id) : undefined, events: [event] });
  }
  const groups: Activity[][] = [];
  for (const row of rows.values()) {
    const previous = groups[groups.length - 1];
    const success = (item: Activity) => item.events[item.events.length - 1].event_type === "action_succeeded";
    if (row.name && previous?.[0].name === row.name && success(row) && success(previous[0])) previous.push(row);
    else groups.push([row]);
  }
  return groups;
}
