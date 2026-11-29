import type { WorkView } from "./types";

export function WorkPullRequest({ pr }: { pr: WorkView["github_pr"] }) {
  if (!pr) return null;
  const state = pr.state === "merged" ? "已合并" : pr.state === "closed" ? "已关闭" : "待合并";
  return (
    <p>
      <a href={`https://github.com/${pr.repository}/pull/${pr.number}`} target="_blank" rel="noreferrer">
        {pr.repository} PR #{pr.number}
      </a>{" · "}{state}{" · "}<code>{pr.head.slice(0, 8)}</code>{" · "}
      {pr.ci === "passed" ? "CI 已通过" : pr.ci === "failed" ? "CI 失败" : "等待 CI 结果"}
    </p>
  );
}
