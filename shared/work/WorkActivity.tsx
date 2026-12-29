import { toolLabel } from "../toolLabels";
import { activityRows } from "./activity";
import type { TimelineEvent, WorkView } from "./types";
import "./WorkActivity.css";

function Time({ event }: { event: TimelineEvent }) {
  const date = new Date(event.created_at);
  return <time dateTime={event.created_at} title={date.toLocaleString()}>
    {date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}
  </time>;
}

export function WorkActivity({ events, actions }: { events: TimelineEvent[]; actions: WorkView["actions"] }) {
  const groups = activityRows(events, actions);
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
            {first.name || group.length > 1 || last.length > 1 ? (
              <details>
                <summary>{heading}</summary>
                {group.map(({ events: steps, name }) => (
                  <div className="activity-stages" key={steps[0].id}>
                    {name && <code>{name}</code>}
                    {steps.map(step => (
                      <span key={step.id}><Time event={step} /> {step.title}</span>
                    ))}
                  </div>
                ))}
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
