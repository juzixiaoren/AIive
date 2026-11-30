import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { act, createElement } from "react";
import { createServer } from "vite";

async function inbox(t, entry) {
  const dom = new JSDOM("");
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true });
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
  const vite = await createServer({
    define: { "import.meta.env.VITE_AIIVE_API_BASE_URL": JSON.stringify("https://aiive.example") },
    configFile: false, optimizeDeps: { noDiscovery: true },
    esbuild: { jsx: "automatic" }, resolve: { dedupe: ["react", "react-dom"] },
    server: { middlewareMode: true, watch: null, hmr: false },
  });
  t.after(() => vite.close());
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.body.appendChild(document.createElement("main")));
  t.after(async () => { await act(async () => root.unmount()); dom.window.close(); });

  const { default: NotificationsPage } = await vite.ssrLoadModule(entry);
  const requests = [];
  t.mock.method(globalThis, "fetch", (url, options) => new Promise(resolve => {
    requests.push({ url, options, resolve });
  }));
  const button = label => [...document.querySelectorAll("button")].find(b => b.textContent === label);
  const click = label => act(async () => button(label).click());
  const reply = (i, body, status = 200) => act(async () => requests[i].resolve(Response.json(body, { status })));
  await act(async () => root.render(createElement(NotificationsPage)));
  return { requests, button, click, reply };
}

test("inbox refresh follows the current category after a reminder action and supports retry", async t => {
  const { requests, button, click, reply } = await inbox(t, "/src/pages/NotificationsPage.tsx");
  const item = { id: "1", event_type: "reminder_created", status: "alerting", title: "喝水" };
  assert.match(document.body.textContent, /正在加载通知/);
  await reply(0, [item]);
  await click("确认完成");
  assert.equal(requests[1].options.method, "POST");
  await click("已执行");
  assert.doesNotMatch(document.body.textContent, /喝水/);
  await reply(1, { ok: true });
  assert.equal(requests[3].url, "api/notifications?category=done");
  await reply(3, [{ ...item, status: "confirmed" }]);
  await reply(2, []);
  assert.match(document.body.textContent, /已确认/);
  await click("未执行");
  await reply(4, {}, 503);
  assert.match(document.body.textContent, /HTTP 503/);
  await click("重试");
  assert.equal(requests[5].url, "api/notifications?category=pending");
  await reply(5, [item]);
  await click("5 分钟后提醒");
  await reply(6, {}, 409);
  assert.match(document.querySelector('[role="alert"]').textContent, /提醒状态已变化/);
  await reply(7, []);
  assert.match(document.body.textContent, /暂无通知/);
  assert.doesNotMatch(document.body.textContent, /HTTP 503/);
  await click("投递失败");
  assert.equal(requests[8].url, "api/notifications?category=failed");
  await reply(8, [{ ...item, status: "failed" }]);
  assert.equal(button("确认完成"), undefined);
  await click("5 分钟后提醒");
  assert.deepEqual(JSON.parse(requests[9].options.body), { action: "snooze", delay_minutes: 5 });
  await reply(9, { ok: true });
  await reply(10, []);
  assert.match(document.body.textContent, /暂无通知/);
});

test("Android isolates late category responses and refreshes a conflicting reschedule", async t => {
  const path = fileURLToPath(new URL("../../apps/android/src/ReminderInbox.tsx", import.meta.url));
  const { requests, button, click, reply } = await inbox(t, "/@fs/" + path.replaceAll("\\", "/"));
  await click("投递失败");
  assert.equal(new URL(requests[1].url).search, "?category=failed&event_type=reminder_created");
  const item = { id: "failed", title: "喝水", status: "failed", event_type: "reminder_created" };
  await reply(1, [item]);
  await reply(0, []);
  assert.match(document.body.textContent, /喝水/);
  assert.equal(button("确认完成"), undefined);
  await click("5 分钟后提醒");
  assert.deepEqual(JSON.parse(requests[2].options.body), { action: "snooze", delay_minutes: 5 });
  await reply(2, {}, 409);
  await reply(3, []);
  assert.match(document.body.textContent, /提醒状态已变化/);
  assert.match(document.body.textContent, /没有投递失败的提醒/);
});
