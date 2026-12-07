import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { act, createElement } from "react";
import { createServer } from "vite";

test("report reader retries the same page and appends its text exactly once", async t => {
  const dom = new JSDOM("");
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true });
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
  const vite = await createServer({
    configFile: false, optimizeDeps: { noDiscovery: true },
    esbuild: { jsx: "automatic" }, resolve: { dedupe: ["react", "react-dom"] },
    server: { middlewareMode: true, watch: null, hmr: false },
  });
  t.after(() => vite.close());
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.body.appendChild(document.createElement("main")));
  t.after(async () => { await act(async () => root.unmount()); dom.window.close(); });
  const { WorkReport } = await vite.ssrLoadModule("/@fs/" + fileURLToPath(new URL("../../shared/work/WorkReport.tsx", import.meta.url)).replaceAll("\\", "/"));
  const calls = [];
  const api = { async reportPage(id, cursor) {
    calls.push([id, cursor]);
    if (calls.length === 1) throw new Error("offline");
    return { content: "末段", next_cursor: null };
  } };
  await act(async () => root.render(createElement(WorkReport, {
    taskId: "work", api, report: { summary: "首段\n", next_cursor: "page2" },
  })));
  const button = () => document.querySelector("button");
  await act(async () => button().click());
  assert.equal(document.querySelector('[role="alert"]').textContent, "offline");
  await act(async () => button().click());
  assert.deepEqual(calls, [["work", "page2"], ["work", "page2"]]);
  assert.equal(document.querySelector("article p").textContent, "首段\n末段");
  assert.equal(button(), null);
  assert.equal(document.querySelector('[role="alert"]'), null);
});

test("report shows mapped stop reasons without exposing internal codes", async t => {
  const dom = new JSDOM("");
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true });
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
  const vite = await createServer({
    configFile: false, optimizeDeps: { noDiscovery: true },
    esbuild: { jsx: "automatic" }, resolve: { dedupe: ["react", "react-dom"] },
    server: { middlewareMode: true, watch: null, hmr: false },
  });
  t.after(() => vite.close());
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.body.appendChild(document.createElement("main")));
  t.after(async () => { await act(async () => root.unmount()); dom.window.close(); });
  const { WorkReport } = await vite.ssrLoadModule("/@fs/" + fileURLToPath(new URL("../../shared/work/WorkReport.tsx", import.meta.url)).replaceAll("\\", "/"));
  const api = { async reportPage() { return { content: "", next_cursor: null }; } };
  const render = async stop_reason => {
    await act(async () => root.render(createElement(WorkReport, {
      taskId: "work", api, report: { summary: "正文", next_cursor: null, stop_reason },
    })));
  };
  await render("no_progress");
  assert.equal(document.querySelector('[role="status"]').textContent, "停止原因 · 连续尝试未取得实质进展");
  await render("unmapped_reason");
  assert.equal(document.querySelector('[role="status"]').textContent, "停止原因 · 任务已停止，详情见报告正文。");
  assert.ok(!document.querySelector('[role="status"]').textContent.includes("unmapped_reason"));
  await render(null);
  assert.equal(document.querySelector('[role="status"]'), null);
  assert.equal(document.querySelector("article p").textContent, "正文");
});
