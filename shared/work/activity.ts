import { toolLabel } from "../toolLabels";
import type { WorkClient } from "./client";
import type { FileMetadata, TimelineEvent, WorkFileKind, WorkView } from "./types";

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
  const success = (item: Activity) => item.events[item.events.length - 1].event_type === "action_succeeded"
    && !item.events.some(step => step.event_type === "action_awaiting_approval" || step.event_type === "action_unknown");
  const groups: Activity[][] = [];
  for (const row of rows.values()) {
    const previous = groups[groups.length - 1];
    if (row.name && previous?.[0].name === row.name && success(row) && success(previous[0])) previous.push(row);
    else groups.push([row]);
  }
  return groups;
}

export function workFiles(view: WorkView) {
  const actions = new Map(view.actions.map(action => [action.id, action]));
  const evidence = view.evidence.map(file => {
    const action = file.action_id && actions.get(file.action_id);
    if (!action) return file;
    return { ...file, summary: "#" + action.sequence + " · " + toolLabel(action.capability_id) + " · " + file.summary };
  });
  const outputs = view.artifacts.filter(file => file.artifact_type !== "shell_log");
  const logs = view.artifacts.filter(file => file.artifact_type === "shell_log");
  return { outputs, logs, evidence };
}

export async function actionFiles(api: WorkClient, view: WorkView, actionId: string, kind: WorkFileKind) {
  // The work view can already include every file. Otherwise query only this action,
  // independent of how many older pages the user has opened in the main list.
  if (!view.metadata_cursors?.[kind]) return view[kind].filter(file => file.action_id === actionId);
  const files: FileMetadata[] = [];
  let cursor = "";
  do {
    const page = await api.files(view.task.task_id, kind, cursor, actionId);
    if (page.visibility_revision !== view.visibility_revision) throw new Error("文件列表已变化，请刷新工作详情。");
    files.push(...page.items.filter(file => file.action_id === actionId));
    cursor = page.next_cursor ?? "";
  } while (cursor);
  return files;
}
