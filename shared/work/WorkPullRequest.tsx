import type { WorkView } from "./types";

export function WorkPullRequest({ pr }: { pr: WorkView["github_pr"] }) {
  if (!pr) return null;
  const state = pr.state === "merged" ? "已合并" : pr.state === "closed" ? "已关闭" : pr.state === "open" ? "待合并" : "状态未知";
  return (
    <p>
      {pr.published ? "本次发布" : "查询记录"} · {" "}
      <a href={`https://github.com/${pr.repository}/pull/${pr.number}`} target="_blank" rel="noreferrer">
        {pr.repository} PR #{pr.number}
      </a>{" · "}{state}{" · "}<code>{pr.head.slice(0, 8)}</code>{" · "}
      {pr.ci === "passed" ? "CI 已通过" : pr.ci === "failed" ? "CI 失败" : pr.ci === "pending" ? "等待 CI 结果" : pr.ci === "head_changed" ? "远端提交已变化" : "CI 未确认"}
      {pr.current_head && pr.current_head !== pr.head && (
        <> · 远端当前版本 <code>{pr.current_head.slice(0, 8)}</code></>
      )}
      {pr.published && <>
        {pr.source_commit && <> · 开发基线 <code>{pr.source_commit.slice(0, 8)}</code></>}
        {" · "}当前运行 <code>{pr.deployed_commit?.slice(0, 8) || "未知"}</code>
      </>}
    </p>
  );
}
