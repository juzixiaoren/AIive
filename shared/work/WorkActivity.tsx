import { toolLabel } from "../toolLabels";
import { useState, type ReactNode } from "react";
import { actionFiles, activityRows } from "./activity";
import type { WorkClient } from "./client";
import { errorMessage, type FileMetadata, type TimelineEvent, type WorkView, type WorkFileKind } from "./types";
import "./WorkActivity.css";

function Time({ event }: { event: TimelineEvent }) {
  const date = new Date(event.created_at);
  return <time dateTime={event.created_at} title={date.toLocaleString()}>
    {date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}
  </time>;
}

interface ActivityProps {
  api: WorkClient;
  view: WorkView;
  renderFile: (kind: WorkFileKind, file: FileMetadata) => ReactNode;
}

function ActionResult({ view, api, renderFile, actionId }: ActivityProps & { actionId: string }) {
  const [files, setFiles] = useState<{ evidence: FileMetadata[]; artifacts: FileMetadata[] }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    setBusy(true);
    setError("");
    try {
      const [evidence, artifacts] = await Promise.all([
        actionFiles(api, view, actionId, "evidence"),
        actionFiles(api, view, actionId, "artifacts"),
      ]);
      setFiles({ evidence, artifacts });
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="action-result">
      {!files && <button type="button" disabled={busy} onClick={() => void load()}>
        {busy ? "正在查找…" : "查看本次结果与文件"}
      </button>}
      {error && <p role="alert">{error}</p>}
      {files && !files.evidence.length && !files.artifacts.length && <small>本次操作没有可查看的文件。</small>}
      {files?.evidence.map(file => renderFile("evidence", file))}
      {files?.artifacts.map(file => renderFile("artifacts", file))}
    </div>
  );
}

export function WorkActivity({ events, ...props }: ActivityProps & { events: TimelineEvent[] }) {
  const { view } = props;
  const groups = activityRows(events, view.actions);
  const sequences = new Map(view.actions.map(action => [action.id, action.sequence]));
  if (!groups.length) return <p>尚无执行记录。</p>;
  return (
    <ol className="work-activity">
      {groups.map(group => {
        const first = group[0], last = group[group.length - 1].events;
        const event = last[last.length - 1];
        const title = first.name ? toolLabel(first.name) : event.title;
        const heading = <span className="activity-heading">
          <span>{title}{group.length > 1 && <b> × {group.length}</b>}</span>
          {first.name && <small>{event.title.replace(/^操作/, "")}</small>}
          <Time event={event} />
        </span>;
        return (
          <li key={first.events[0].id} data-event={event.event_type}>
            {event.action_id || group.length > 1 || last.length > 1 ? (
              <details>
                <summary>{heading}</summary>
                {group.map(({ events: steps, name }) => {
                  const latest = steps[steps.length - 1];
                  const id = latest.action_id;
                  const sequence = id && sequences.get(id);
                  return (
                    <div className="activity-stages" key={steps[0].id}>
                      <div className="activity-meta">
                        <code>{sequence && "#" + sequence + " · "}{name || latest.title}</code>
                        <Time event={latest} />
                      </div>
                      {id && <ActionResult {...props} key={[id, view.visibility_revision, latest.sequence].join("/")} actionId={id} />}
                      {steps.length > 1 && <details>
                        <summary>执行阶段</summary>
                        {steps.map(step => (
                          <div key={step.id}><Time event={step} /> {step.title}</div>
                        ))}
                      </details>}
                    </div>
                  );
                })}
              </details>
            ) : heading}
          </li>
        );
      })}
    </ol>
  );
}

export function Usage({ usage }: { usage: WorkView["task"]["usage"] }) {
  if (!usage) return null;
  const stats = [
    ["模型调用", usage.model_calls], ["累计输入", usage.prompt_tokens],
    ["单次输入峰值", usage.peak_input_tokens], ["累计输出", usage.completion_tokens],
  ] as const;
  return <>
    <dl className="work-usage">
      {stats.map(([label, value]) => value != null && <div key={label}><dt>{label}</dt><dd>{value.toLocaleString()}</dd></div>)}
      {!!usage.prompt_tokens && usage.cache_read_tokens != null && (
        <div><dt>输入缓存命中率</dt><dd>{(usage.cache_read_tokens / usage.prompt_tokens * 100).toFixed(1)}%</dd></div>
      )}
    </dl>
    <p>控制调用 {usage.control_calls} 次，其中拒绝 {usage.control_rejections} 次</p>
  </>;
}
