import { workFiles } from "../../../../shared/work/activity";
import { WorkActivity, Usage } from "../../../../shared/work/WorkActivity";
import { useState } from "react";
import {
  buckets,
  deviceLabel,
  statusLabel,
  type Attention,
  type Bucket,
} from "../../../../shared/work/types";
import {
  actionLabels,
  attentionHelp,
  goalControls,
  performAttention,
  type PlanChanges,
} from "../../../../shared/work/operations";
import type {
  WorkController,
  WorkState,
} from "../../../../shared/work/controller";
import { useWorkCenter } from "./useWorkCenter";
import { ContinuationForm } from "../../../../shared/work/ContinuationForm";
import { WorkReport } from "../../../../shared/work/WorkReport";
import { WorkFeedback } from "../../../../shared/work/WorkFeedback";
import { WorkPullRequest } from "../../../../shared/work/WorkPullRequest";
import { WorkResume } from "../../../../shared/work/WorkResume";
import { Subagents } from "../../../../shared/work/Subagents";
import { WorkerPlan } from "../../../../shared/work/WorkerPlan";
import WorkFile from "./WorkFile";
import PlanEditor from "./PlanEditor";
import "./work.css";

function AttentionCard({
  item,
  state,
  controller,
  onEdit,
}: {
  item: Attention;
  state: WorkState;
  controller: WorkController;
  onEdit: (item: Attention, answer: string) => void;
}) {
  const [answer, setAnswer] = useState("");
  return (
    <article className="mobile-attention">
      <h3>{item.title}</h3>
      <p>{item.description}</p>
      <p className="mobile-hint">{attentionHelp[item.kind]}</p>
      {item.expires_at && (
        <small>有效期至 {new Date(item.expires_at).toLocaleString()}</small>
      )}
      {item.preview && <pre>{JSON.stringify(item.preview, null, 2)}</pre>}
      {(["goal_question", "task_question", "action_reconciliation"].includes(item.kind)) && (
        <label>
          {item.kind === "action_reconciliation" ? "你核对到的外部结果" : "你的回答"}
          <textarea
            maxLength={item.kind === "action_reconciliation" ? 500 : 2000}
            value={answer}
            onChange={(e) => setAnswer(e.target.value)}
          />
        </label>
      )}
      <div className="mobile-actions">
        {item.allowed_actions.map((action) => (
          <button
            key={action}
            disabled={
              state.busy ||
              (["answer", "send_input", "completed", "not_executed"].includes(action) && !answer.trim())
            }
            onClick={() => {
              if (action === "not_executed" && !window.confirm("确认此操作从未执行？尚未结束的任务将重新派发此操作。"))
                return;
              if (action === "modify" || action === "modify_plan") {
                onEdit(item, answer);
                return;
              }
              if (
                action === "deny" &&
                !window.confirm("拒绝操作会使当前工作失败，确认拒绝？")
              )
                return;
              if (
                action === "reject" &&
                !window.confirm(
                  item.kind === "goal_question"
                    ? "跳过当前步骤？目标不会被拒绝。"
                    : "拒绝整个目标？",
                )
              )
                return;
              void controller
                .act(() =>
                  performAttention(
                    controller.api,
                    state.selected,
                    item,
                    action,
                    answer,
                  ),
                )
                .then((ok) => {
                  if (ok) setAnswer("");
                });
            }}
          >
            {item.kind === "goal_question" && action === "reject"
              ? "跳过当前步骤"
              : actionLabels[action] || action}
          </button>
        ))}
      </div>
    </article>
  );
}

function WorkDetail({
  state,
  controller,
  onOpenWork,
}: {
  state: WorkState;
  controller: WorkController;
  onOpenWork: (id: string) => void;
}) {
  const [editing, setEditing] = useState<{
    item?: Attention;
    answer: string;
  } | null>(null);
  const view = state.view;
  if (!view)
    return (
      <p>{state.detailLoading ? "正在读取详情…" : "工作不可用，请刷新后重试。"}</p>
    );
  const goal = view.goal,
    task = view.task;
  const { outputs, logs, evidence } = workFiles(view);
  const save = (changes: PlanChanges) => {
    void controller
      .act(() =>
        editing?.item
          ? performAttention(
              controller.api,
              task.task_id,
              editing.item,
              editing.item.kind === "goal_question" ? "modify_plan" : "modify",
              editing.answer || "按修改后的计划继续",
              changes,
            )
          : controller.api.goal(task.task_id, "modify", changes),
      )
      .then((ok) => {
        if (ok) setEditing(null);
      });
  };
  return (
    <div className="mobile-detail">
      <section>
        <small>
          {statusLabel(task.task_status, task.bucket_reason)}
        </small>
        <h1>{task.title}</h1>
        <p>{task.goal}</p>
        <p className="mobile-hint">{deviceLabel(view.target_device)}</p>
        <small>更新于 {new Date(task.updated_at).toLocaleString()}</small>
        {task.last_error && <p role="alert">{task.last_error}</p>}
        {view.next_check_at && <p>下次检查 · {new Date(view.next_check_at).toLocaleString()}</p>}
        <WorkPullRequest pr={view.github_pr} />
        <WorkerPlan key={task.task_id} steps={task.worker_plan} />
        <WorkResume task={view.task} controller={controller} busy={state.busy} />
        <Subagents view={view} onSelect={(id) => controller.select(id)} statusLabel={statusLabel} />
        {view.data_warning && <p>部分记录未完整读取，请刷新检查。</p>}
      </section>
      {view.attention_items.length > 0 && (
        <section>
          <h2>待你处理</h2>
          {view.attention_items.map((item) => (
            <AttentionCard
              key={item.id}
              item={item}
              state={state}
              controller={controller}
              onEdit={(item, answer) => setEditing({ item, answer })}
            />
          ))}
        </section>
      )}
      {goal && (
        <section>
          <h2>目标计划 · {statusLabel(goal.status)}</h2>
          <p>{goal.summary}</p>
          <progress
            aria-label="目标步骤完成进度"
            value={goal.progress.done}
            max={Math.max(1, goal.progress.total)}
          />
          <p>
            {goal.progress.done} / {goal.progress.total} 步完成 ·{" "}
            {goal.progress.waiting} 步等待 · {goal.progress.failed} 步失败
          </p>
          {goal.deadline && (
            <small>
              截止 {new Date(goal.deadline).toLocaleString()} · {goal.timezone}
            </small>
          )}
          {goal.blocked_reason && <p>{goal.blocked_reason}</p>}
          <ul>
            {goal.acceptance.map((a, i) => (
              <li key={i}>{a}</li>
            ))}
          </ul>
          <ol className="mobile-steps">
            {goal.steps.map((step) => (
              <li key={step.id}>
                <h3>{step.title}</h3>
                <small>
                  {statusLabel(step.status)} ·{" "}
                  {
                    (
                      {
                        autonomous: "自动执行",
                        interactive: "用户参与",
                        approval_required: "步骤审批",
                      } as Record<string, string>
                    )[step.kind]
                  }
                </small>
                {step.note && <p>{step.note}</p>}
                {step.legacy_trigger_pending_migration && <small>历史触发规则待迁移</small>}
                {step.next_trigger_at && (
                  <p>
                    下次触发 {new Date(step.next_trigger_at).toLocaleString()}
                  </p>
                )}
                <ul>
                  {step.acceptance.map((a, i) => (
                    <li key={i}>{a}</li>
                  ))}
                </ul>
              </li>
            ))}
          </ol>
          <div className="mobile-actions">
            {goalControls(goal.status).map((action) => (
              <button
                disabled={state.busy}
                key={action}
                onClick={() => {
                  if (action === "modify") {
                    setEditing({ answer: "" });
                    return;
                  }
                  if (
                    ["end", "reject"].includes(action) &&
                    !window.confirm(
                      action === "end"
                        ? "结束目标？已启动的外部操作可能仍会完成。"
                        : "拒绝整个目标？",
                    )
                  )
                    return;
                  void controller.act(() =>
                    controller.api.goal(task.task_id, action),
                  );
                }}
              >
                {
                  {
                    confirm: "确认计划",
                    modify: "修改计划",
                    reject: "拒绝目标",
                    pause: "暂停",
                    resume: "恢复",
                    end: "结束目标",
                  }[action]
                }
              </button>
            ))}
          </div>
          {view.bucket !== "ended" && (
            <p className="mobile-hint">
              暂停不保证立即中断当前操作；结束不会撤销已启动的外部副作用。
            </p>
          )}
          {editing && (
            <PlanEditor
              key={`${task.task_id}:${goal.revision}`}
              goal={goal}
              busy={state.busy}
              onSave={save}
              onClose={() => setEditing(null)}
            />
          )}
        </section>
      )}
      {!goal && view.bucket !== "ended" && (
        <section>
          <button
            disabled={state.busy}
            onClick={() => {
              if (window.confirm("取消工作？已启动的外部操作可能仍会完成。"))
                void controller.act(() => controller.api.cancel(task.task_id));
            }}
          >
            取消工作
          </button>
          <p className="mobile-hint">取消不保证已启动的外部副作用立即停止。</p>
        </section>
      )}
      <section>
        <h2>工作过程</h2>
        <WorkActivity events={state.timeline} view={view} api={controller.api}
          renderFile={(kind, file) => (
            <WorkFile key={file.id} task={task.task_id} file={file} kind={kind} />
          )}
        />
        {state.historyMore && (
          <button
            disabled={state.detailLoading}
            onClick={() => void controller.history()}
          >
            读取更早的记录
          </button>
        )}
      </section>
      <section>
        <h2>工作成果</h2>
        {task.report && (
          <WorkReport key={`${task.task_id}:${view.visibility_revision}:${task.report.next_cursor}`}
            report={task.report} taskId={task.task_id} api={controller.api} className="mobile-file" />
        )}
        {view.experience_id && (
          <WorkFeedback key={view.experience_id} id={view.experience_id} api={controller.api} />
        )}
        {!task.report && !outputs.length && (
          <p>暂时没有成果。</p>
        )}
        {outputs.map((file) => (
          <WorkFile
            key={file.id}
            task={task.task_id}
            file={file}
            kind="artifacts"
          />
        ))}
        {view.metadata_cursors?.artifacts && (
          <button disabled={state.detailLoading} onClick={() => void controller.olderFiles("artifacts")}>加载更早的文件</button>
        )}
        {(logs.length > 0 || view.evidence.length > 0 || view.metadata_cursors?.evidence) && (
          <details>
            <summary>执行记录与日志</summary>
            {logs.map((file) => (
              <WorkFile
                key={file.id}
                task={task.task_id}
                file={file}
                kind="artifacts"
              />
            ))}
            {evidence.map((file) => (
              <WorkFile
                key={file.id}
                task={task.task_id}
                file={file}
                kind="evidence"
              />
            ))}
            {view.metadata_cursors?.evidence && (
              <button disabled={state.detailLoading} onClick={() => void controller.olderFiles("evidence")}>加载更早的证据</button>
            )}
          </details>
        )}
        <ContinuationForm view={view} api={controller.api} onOpen={onOpenWork} />
      </section>
      <details>
        <summary>技术执行详情（{view.task.usage?.actions ?? view.actions.length} 个动作）</summary>
        <Usage usage={view.task.usage} />
        <p>设备操作由设备日志核对。其他未知操作可在工作详情中确认结果。</p>
        {view.actions.map((action) => (
          <article key={action.id}>
            <h3>{action.capability_id}</h3>
            <p>
              {statusLabel(action.status)} · 风险 {action.risk_level}
            </p>
            <small>{action.id}</small>
          </article>
        ))}
      </details>
    </div>
  );
}

export default function WorkCenter({
  taskId = "",
  onBack,
}: {
  taskId?: string;
  onBack?: () => void;
}) {
  const [selected, setSelected] = useState(taskId);
  const { controller, state, connectionError } = useWorkCenter(selected);
  return (
    <main className="mobile-work">
      <header className="mobile-work-header">
        {selected ? (
          <button
            onClick={() => {
              setSelected("");
              onBack?.();
            }}
          >
            ‹ 工作列表
          </button>
        ) : (
          <h1>工作</h1>
        )}
        <button
          disabled={selected ? state.detailLoading : state.inboxLoading}
          onClick={() => void controller.refresh()}
        >
          刷新
        </button>
      </header>
      {state.error && <p role="alert">{state.error}</p>}
      {selected && state.detailError && <p role="alert">{state.detailError}</p>}
      {!selected && state.inboxError && <p role="alert">{state.inboxError}</p>}
      {connectionError && <p role="status">{connectionError}</p>}
      {selected ? (
        <WorkDetail key={selected} state={state} controller={controller} onOpenWork={setSelected} />
      ) : (
        <>
          <p className="mobile-hint">从对话委派，在这里接着处理。</p>
          <div className="mobile-buckets" role="tablist" aria-label="工作分类">
            {Object.entries(buckets).map(([key, label]) => (
              <button
                role="tab"
                aria-selected={key === state.bucket}
                key={key}
                onClick={() => controller.bucket(key as Bucket)}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="mobile-inbox">
            {!state.items.length && !state.inboxError && (
              <p>
                {state.inboxLoading ? "正在读取工作…" : "这个分类暂时没有工作。"}
              </p>
            )}
            {state.items.map((item) => (
              <button
                className="mobile-work-card"
                key={item.task_id}
                onClick={() => setSelected(item.task_id)}
              >
                <strong>{item.title}</strong>
                <span>{statusLabel(item.task_status, item.bucket_reason)}</span>
                {item.primary_attention && (
                  <small>
                    {item.primary_attention.title} · {item.attention_count}{" "}
                    项待处理
                  </small>
                )}
                {item.progress && (
                  <small>
                    {item.progress.done} / {item.progress.total} 步完成
                  </small>
                )}
              </button>
            ))}
          </div>
          {state.more && (
            <button
              disabled={state.inboxLoading}
              onClick={() => void controller.more()}
            >
              加载更多
            </button>
          )}
        </>
      )}
    </main>
  );
}
