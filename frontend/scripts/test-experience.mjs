import assert from "node:assert/strict";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { act, createElement } from "react";
import { createServer } from "vite";

async function setup(t, plugins = [], base = "/") {
  const dom = new JSDOM("", { url: "https://aiive.example/evolution" });
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true });
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
  const { createRoot } = await import("react-dom/client");
  const vite = await createServer({
    base, plugins, configFile: false, optimizeDeps: { noDiscovery: true }, esbuild: { jsx: "automatic" },
    resolve: { dedupe: ["react", "react-dom"] },
    server: { middlewareMode: true, watch: null, hmr: false },
  });
  t.after(() => vite.close());
  const root = createRoot(document.body.appendChild(document.createElement("main")));
  t.after(async () => { await act(() => root.unmount()); dom.window.close(); });
  return { vite, root };
}

test("review an older episode, retry a failed page and retain feedback on return", async (t) => {
  const { vite, root } = await setup(t);
  const { default: Page } = await vite.ssrLoadModule("/src/pages/SelfEvolutionPage.tsx");
  const episode = (id, title) => ({
    id, title, kind: "turn", family: "document", outcome: "unknown",
    completed_at: "2026-11-27T10:00:00Z", uses: [], metrics: {},
  });
  const recent = episode("new", "概括正文");
  const older = episode("old", "检查附录");
  let attempts = 0;
  let forgotten = false;
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input, window.location);
    if (url.pathname === "/api/experience") {
      return Response.json({ episodes: [recent], episodes_next_cursor: forgotten ? null : "a+b|old", candidates: [], insights: [] });
    }
    if (url.pathname === "/api/experience/episodes") {
      assert.equal(url.searchParams.get("cursor"), "a+b|old");
      if (++attempts === 1) throw new Error("连接中断");
      return Response.json({ items: [older], next_cursor: null });
    }
    if (url.pathname === "/api/experience/episodes/old/feedback") {
      assert.deepEqual(JSON.parse(init.body), { kind: "rework" });
      return Response.json({ ...older, feedback: "rework", outcome: "rework", result_preview: "这是附录摘要" });
    }
    assert.equal(url.pathname, "/api/experience/episodes/old");
    if (forgotten) return Response.json({ detail: "episode_not_found" }, { status: 404 });
    return Response.json({ ...older, result_preview: "这是附录摘要" });
  });
  const button = text => [...document.querySelectorAll("button")].find(b => b.textContent.includes(text));
  const click = text => act(() => button(text).click());

  await act(() => root.render(createElement(Page, { onOpenWork: () => {} })));
  assert.ok(button("概括正文"));
  await click("加载更早的经历");
  assert.match(document.querySelector('[role="alert"]').textContent, /连接中断/);
  await click("加载更早的经历");
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.equal(button("加载更早的经历"), undefined);
  await click("检查附录");
  assert.match(document.querySelector("article").textContent, /当时的答复.*这是附录摘要/s);
  await click("返工");
  assert.equal(button("返工").getAttribute("aria-pressed"), "true");
  await click("返回列表");
  assert.match(button("检查附录").textContent, /返工/);
  assert.ok(button("概括正文"));
  await click("检查附录");
  forgotten = true;
  await click("刷新");
  assert.equal(document.querySelector("article"), null);
  assert.equal(button("检查附录"), undefined);
  assert.match(document.querySelector('[role="alert"]').textContent, /不可用/);
});

async function setupShell(t, base) {
  const { vite, root } = await setup(t, [{
    name: "routing-shell-stubs",
    transform(_, id) {
      if (id.endsWith("/settings/ToolTrustControl.tsx")) return "export function ToolTrustControl() { return null; }";
      if (id.endsWith("/pages/ChatPage.tsx")) return `
        import { createElement } from "react";
        export default function ChatPage({ onOpenWork }) {
          return createElement("button", { onClick: () => onOpenWork("from-chat") }, "打开委派工作");
        }
      `;
    },
  }], base);
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: window.localStorage });
  Object.defineProperty(globalThis, "location", { configurable: true, value: window.location });
  Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: class { close() {} } });
  const { default: App } = await vite.ssrLoadModule("/src/App.tsx");
  return { vite, render: key => act(async () => root.render(createElement(App, { key }))) };
}

test("login and authenticated reload preserve the requested evolution page", async (t) => {
  const { vite, render } = await setupShell(t);
  t.mock.method(globalThis, "fetch", async input => {
    switch (new URL(input, window.location).pathname) {
      case "/api/auth/status": return Response.json({ initialized: true });
      case "/api/auth/me": return Response.json({ username: "owner" });
      case "/api/experience": return Response.json({ episodes: [], candidates: [], insights: [] });
      default: return Response.json({});
    }
  });
  window.history.replaceState({}, "", "/evolution?from=review#history");
  await render("anonymous");
  assert.equal(window.location.pathname, "/login");
  window.localStorage.setItem("aiive.auth.token", "fixture");
  // Remount on the login history entry as a browser reload would.
  for (const key of ["login-restored", "authenticated-reload"]) {
    await render(key);
    assert.equal(window.location.href, "https://aiive.example/evolution?from=review#history");
    // Lazy page imports settle after the gate switches to authenticated.
    await act(async () => { await vite.ssrLoadModule("/src/pages/SelfEvolutionPage.tsx"); });
    assert.equal(document.querySelector("h2")?.textContent, "自进化中心");
  }
});

test("work URLs restore selections through login, reload and browser history", async (t) => {
  const { vite, render } = await setupShell(t, "/aiive/");
  const requested = [];
  t.mock.method(globalThis, "fetch", async input => {
    const fullPath = new URL(input, window.location).pathname;
    assert.ok(fullPath.startsWith("/aiive/api/"), fullPath);
    const path = fullPath.slice("/aiive".length);
    switch (path) {
      case "/api/auth/status": return Response.json({ initialized: true });
      case "/api/auth/me": return Response.json({ username: "owner" });
      case "/api/conversation/current": return Response.json({ thread_id: "thread" });
      case "/api/agent-tasks/inbox": return Response.json({
        items: [{ task_id: "from-list", title: "待处理工作", task_status: "queued" }],
        next_cursor: null, has_more: false,
      });
      default:
        assert.match(path, /^\/api\/agent-tasks\/[^/]+\/work-view$/);
        requested.push(path.split("/")[3]);
        return Response.json({ detail: "not_found" }, { status: 404 });
    }
  });
  const click = (selector, label) => act(async () =>
    [...document.querySelectorAll(selector)].find(node => node.textContent === label).click(),
  );
  const history = action => act(() => new Promise(resolve => {
    window.addEventListener("popstate", resolve, { once: true });
    window.history[action]();
  }));

  window.history.replaceState({}, "", "/aiive/work?task=from-link");
  await render("anonymous");
  assert.equal(window.location.pathname, "/aiive/login");
  window.localStorage.setItem("aiive.auth.token", "fixture");
  await render("authenticated");
  await act(async () => { await vite.ssrLoadModule("/src/pages/TaskCenterPage.tsx"); });
  assert.equal(window.location.pathname + window.location.search, "/aiive/work?task=from-link");
  assert.equal(requested.at(-1), "from-link");
  await click("button", "待处理工作排队中");
  assert.equal(window.location.search, "?task=from-list");
  assert.equal(requested.at(-1), "from-list");
  await history("back");
  assert.equal(requested.at(-1), "from-link");
  await history("forward");
  assert.equal(requested.at(-1), "from-list");
  await render("reload");
  assert.equal(document.querySelector('nav a[aria-current="page"]').textContent, "工作");
  assert.equal(requested.at(-1), "from-list");
  await click("nav a", "对话");
  await click("button", "打开委派工作");
  assert.equal(window.location.pathname + window.location.search, "/aiive/work?task=from-chat");
  assert.equal(requested.at(-1), "from-chat");
});


test("an invalid trust catalog stays local to the settings dialog and can be reloaded", async t => {
  const { vite, root } = await setup(t);
  const { ToolTrustControl } = await vite.ssrLoadModule("/../shared/settings/ToolTrustControl.tsx");
  const valid = { mode: "standard", tools: [], approval_exempt_capabilities: [] };
  const replies = [{}, { ...valid, tools: [null] }, valid, { mode: "full_trust" }, valid];
  const methods = [];
  const apiFetch = async (_path, init) => {
    methods.push(init.method || "GET");
    return Response.json(replies.shift());
  };
  await act(async () => root.render(createElement(ToolTrustControl, { apiFetch })));
  const trigger = document.querySelector(".tool-trust-trigger");
  const dialog = document.querySelector("dialog");
  dialog.showModal = () => dialog.setAttribute("open", "");
  assert.equal(trigger.title, "无法同步工具信任模式");
  await act(async () => trigger.click());
  const reload = () => [...dialog.querySelectorAll("button")].find(button => button.textContent === "重新加载");
  assert.match(dialog.querySelector('[role="alert"]').textContent, /读取工具信任设置失败/);
  assert.equal(dialog.querySelector("form"), null);
  await act(async () => reload().click());
  assert.match(trigger.textContent, /标准模式/);
  await act(async () => dialog.querySelector("form").dispatchEvent(
    new window.Event("submit", { cancelable: true, bubbles: true }),
  ));
  assert.match(dialog.querySelector('[role="alert"]').textContent, /未能确认保存结果/);
  assert.equal(dialog.querySelector("form"), null);
  await act(async () => reload().click());
  assert.ok(dialog.querySelector("form"));
  assert.deepEqual(methods, ["GET", "GET", "GET", "PUT", "GET"]);
});
