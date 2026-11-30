import assert from "node:assert/strict";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { act, createElement } from "react";
import { createServer } from "vite";

test("inbox refresh follows the current category after a reminder action and supports retry", async t => {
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

  const { default: NotificationsPage } = await vite.ssrLoadModule("/src/pages/NotificationsPage.tsx");
  const requests = [];
  t.mock.method(globalThis, "fetch", (url, options) => new Promise(resolve => {
    requests.push({ url, options, resolve });
  }));
  const button = label => [...document.querySelectorAll("button")].find(b => b.textContent === label);
  const click = label => act(async () => button(label).click());
  const reply = (i, body, status = 200) => act(async () => requests[i].resolve(Response.json(body, { status })));
  const item = { id: "1", event_type: "reminder_created", status: "alerting", title: "喝水" };
  await act(async () => root.render(createElement(NotificationsPage)));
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
