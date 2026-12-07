import type { WorkController } from "./controller";
import type { WorkView } from "./types";

export function WorkResume({ task, controller, busy }: {
  task: WorkView["task"];
  controller: WorkController;
  busy: boolean;
}) {
  const resume = task.resume;
  if (!resume) return null;
  const { version, confirmations, legacy_steps } = resume;

  return (
    <section>
      {confirmations.length > 0 && (
        <>
          <p>继续执行前，请确认以下从旧目标迁移的待处理事项。</p>
          <ul>{confirmations.map((item) => {
            const [kind, id] = item.split(":");
            const step = legacy_steps?.find((entry) => entry.id === id)?.title || id;
            const label = kind === "approval" ? `允许执行步骤「${step}」`
              : kind === "input" ? `继续处理等待输入的步骤「${step}」`
              : "继续此目标";
            return <li key={item}>{label}</li>;
          })}</ul>
        </>
      )}
      <button
        disabled={busy}
        onClick={() => void controller.act(() => controller.api.resume(task.task_id, version, confirmations))}
      >
        {confirmations.length ? "确认并恢复" : "恢复任务"}
      </button>
    </section>
  );
}
