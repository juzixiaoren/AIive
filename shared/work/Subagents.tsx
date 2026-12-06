import type { WorkView } from "./types";

export function Subagents({ view, onSelect, statusLabel }: {
  view: WorkView;
  onSelect(taskId: string): void;
  statusLabel(status: string): string;
}) {
  const children = view.subagents ?? [];
  const parent = view.parent_task_id;
  if (!parent && !children.length) return null;
  return (
    <section aria-label="子任务">
      {parent && <button type="button" onClick={() => onSelect(parent)}>返回父任务</button>}
      {children.length > 0 && (
        <>
          <h2>子任务</h2>
          <ul>
            {children.map((child) => (
              <li key={child.task_id}>
                <button type="button" onClick={() => onSelect(child.task_id)}>
                  {child.title} · {statusLabel(child.status)}
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
