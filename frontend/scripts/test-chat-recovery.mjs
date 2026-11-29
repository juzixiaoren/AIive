import { createHash, webcrypto } from "node:crypto";
import assert from "node:assert/strict";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { act, createElement } from "react";
import { createServer } from "vite";

function useLanCrypto(t) {
  const cryptoDescriptor = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  Object.defineProperty(globalThis, "crypto", {
    configurable: true, value: { getRandomValues: webcrypto.getRandomValues.bind(webcrypto) },
  });
  t.after(() => {
    if (cryptoDescriptor) Object.defineProperty(globalThis, "crypto", cryptoDescriptor);
    else delete globalThis.crypto;
  });
}

async function setupChat(t) {
  const dom = new JSDOM("", { url: "https://aiive.example/" });
  Object.assign(globalThis, {
    window: dom.window,
    document: dom.window.document,
    localStorage: dom.window.localStorage,
    IS_REACT_ACT_ENVIRONMENT: true,
    requestAnimationFrame: callback => setTimeout(callback, 0),
  });
  Object.defineProperty(globalThis, "navigator", { value: dom.window.navigator, configurable: true });
  dom.window.HTMLElement.prototype.scrollTo = () => {};
  const sockets = [];
  globalThis.WebSocket = class {
    constructor(url) { this.url = url; sockets.push(this); }
    close() {}
  };

  const vite = await createServer({
    configFile: false, optimizeDeps: { noDiscovery: true },
    esbuild: { jsx: "automatic" }, resolve: { dedupe: ["react", "react-dom"] },
    server: { middlewareMode: true, watch: null, hmr: false },
  });
  t.after(() => vite.close());
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.body.appendChild(document.createElement("main")));
  t.after(async () => { await act(async () => root.unmount()); dom.window.close(); });
  const { default: ChatPage } = await vite.ssrLoadModule("/src/pages/ChatPage.tsx");
  return { sockets, render: () => act(async () => root.render(createElement(ChatPage))) };
}

test("chat can retry a failed handshake and recovers automatically when back online", async (t) => {
  const { sockets, render } = await setupChat(t);
  let attempts = 0;
  t.mock.method(globalThis, "fetch", async input => {
    switch (new URL(input, window.location).pathname) {
      case "/api/conversation/current":
        return ++attempts === 1
          ? Response.json({ detail: "服务暂时不可用" }, { status: 503 })
          : Response.json({ thread_id: "thread" });
      case "/api/threads/thread/messages":
        return Response.json({ messages: [], next_cursor: null, has_more: false });
      case "/api/conversation/status":
        return attempts === 2
          ? Response.json({ detail: "暂时无法读取执行状态" }, { status: 503 })
          : Response.json({ thread_id: "thread", state: "idle" });
      default:
        assert.fail(input);
    }
  });
  const retryButton = () => [...document.querySelectorAll("button")]
    .find(button => button.textContent === "重新同步对话");
  const composer = () => document.querySelector("textarea");

  await render();
  assert.equal(document.querySelector('[role="alert"]').textContent, "服务暂时不可用");
  assert.equal(composer().disabled, true);
  await act(async () => retryButton().click());
  assert.equal(document.querySelector('[role="alert"]').textContent, "暂时无法读取执行状态");
  assert.equal(composer().disabled, true);
  assert.equal(sockets.length, 0);

  await act(async () => {
    window.dispatchEvent(new window.Event("online"));
    window.dispatchEvent(new window.Event("online"));
  });
  assert.equal(attempts, 3);
  assert.equal(composer().disabled, false);
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.equal(retryButton(), undefined);
  assert.deepEqual(sockets.map(socket => socket.url), ["wss://aiive.example/ws/thread"]);
});

test("socket recovery keeps the expanded range and rechecks forgotten messages", async (t) => {
  const { sockets, render } = await setupChat(t);
  let recovered = false;
  const queries = [];
  const page = (texts, cursor) => Response.json({
    messages: texts.map(content => ({ event_id: content, content, role: "user" })),
    next_cursor: cursor, has_more: cursor !== null, visibility_revision: recovered ? 2 : 1,
  });
  t.mock.method(globalThis, "fetch", async input => {
    const url = new URL(input, window.location);
    if (url.pathname === "/api/conversation/current") return Response.json({ thread_id: "thread" });
    if (url.pathname === "/api/conversation/status") return Response.json({ thread_id: "thread", state: "idle" });
    assert.equal(url.pathname, "/api/threads/thread/messages");
    const query = [url.searchParams.get("before_sequence"), url.searchParams.get("from_sequence")];
    queries.push(query);
    if (query[0]) {
      return recovered ? page(["old visible message"], null)
        : page(["old visible message", "forgotten message"], 25);
    }
    return recovered ? page(["new reply"], 50) : page(["recent message"], 50);
  });
  const loadOlder = () => [...document.querySelectorAll("button")]
    .find(button => button.textContent === "加载更早消息");
  await render();
  await act(async () => loadOlder().click());
  assert.match(document.body.textContent, /old visible message.*forgotten message.*recent message/s);

  recovered = true;
  await act(async () => sockets[0].onmessage({
    data: JSON.stringify({ type: "execution_status", data: { thread_id: "thread", state: "idle" } }),
  }));
  assert.deepEqual(queries, [[null, null], ["50", null], [null, "25"], ["50", "25"]]);
  assert.match(document.body.textContent, /old visible message.*new reply/s);
  assert.doesNotMatch(document.body.textContent, /forgotten message/);
  assert.ok(loadOlder(), "the cursor into unopened history is preserved");
});

test("IME confirmation leaves the draft intact and a retry key expires after delivery", async t => {
  const { render } = await setupChat(t);
  const turns = [];
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const path = new URL(input, window.location).pathname;
    if (path === "/api/conversation/current") return Response.json({ thread_id: "thread" });
    if (path === "/api/conversation/status") return Response.json({ state: "idle", thread_id: "thread" });
    if (path === "/api/threads/thread/messages") return Response.json({ messages: [], has_more: false });
    assert.equal(path, "/api/chat/stream");
    turns.push(JSON.parse(init.body));
    if (turns.length === 1) throw new Error("network lost before acknowledgement");
    return new Response('event: done\ndata: {"thread_id":"thread","reply":"OK"}\n\n');
  });
  useLanCrypto(t);
  await render();
  const input = document.querySelector("textarea");
  const type = () => act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(input, "继续");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  const enter = (options = {}) => act(async () => {
    input.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter", bubbles: true, ...options }));
  });
  await type();
  await enter({ isComposing: true });
  await enter({ keyCode: 229 });
  await enter({ shiftKey: true });
  assert.equal(input.value, "继续");
  assert.equal(turns.length, 0);
  await enter();
  assert.equal(turns.length, 1);
  await enter();
  assert.equal(input.value, "");
  await type();
  await enter();
  assert.deepEqual(turns.map(turn => turn.message), ["继续", "继续", "继续"]);
  assert.match(turns[0].turn_id, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  assert.equal(turns[0].turn_id, turns[1].turn_id);
  assert.notEqual(turns[1].turn_id, turns[2].turn_id);
});

test("pasting a screenshot uses the upload queue and sends only the completed attachment", async t => {
  const { render } = await setupChat(t);
  useLanCrypto(t);
  let downloads = 0;
  let sent;
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const path = new URL(input, window.location).pathname;
    if (path === "/api/conversation/current") return Response.json({ thread_id: "thread" });
    if (path === "/api/conversation/status") return Response.json({ state: "idle", thread_id: "thread" });
    if (path === "/api/threads/thread/messages") return Response.json({ messages: [], has_more: false });
    if (path === "/api/attachments/upload-id/content") return new Response(++downloads === 1 ? "PNG fixture" : "png fixture");
    assert.equal(path, "/api/chat/stream");
    sent = JSON.parse(init.body);
    return new Response('event: done\ndata: {"thread_id":"thread","reply":"OK"}\n\n');
  });
  const requests = [];
  class Upload {
    upload = {};
    headers = {};
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader(key, value) { this.headers[key] = value; }
    send(file) { this.file = file; requests.push(this); }
    abort() {}
  }
  const originalXHR = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = Upload;
  t.after(() => {
    if (originalXHR) globalThis.XMLHttpRequest = originalXHR;
    else delete globalThis.XMLHttpRequest;
  });
  await render();
  const input = document.querySelector("textarea");
  const send = () => [...document.querySelectorAll("button")].find(button => button.textContent === "发送");
  const paste = async (files, text = "") => {
    const event = new window.Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", { value: { files, items: [], getData: () => text } });
    await act(async () => input.dispatchEvent(event));
    return event.defaultPrevented;
  };
  const image = new File(["png fixture"], "image", { type: "image/png" });
  assert.equal(await paste([], "普通文本"), false);
  assert.equal(await paste(Array(6).fill(image)), true);
  assert.equal(requests.length, 0);
  assert.match(document.querySelector('[role="alert"]').textContent, /最多 5 个/);
  assert.equal(await paste([image]), true);
  assert.equal(requests.length, 1);
  const upload = requests[0];
  assert.equal(upload.method, "POST");
  assert.equal(new URL(upload.url).pathname, "/api/attachments");
  assert.equal(upload.file.name, "image.png");
  assert.equal(send().disabled, true);
  assert.equal(sent, undefined);
  upload.status = 200;
  upload.responseText = JSON.stringify({ id: "upload-id", filename: "image.png", mime: "image/png", size: 11, sha256: createHash("sha256").update("png fixture").digest("hex") });
  await act(async () => upload.onload());
  assert.equal(send().disabled, false);
  await act(async () => send().click());
  assert.deepEqual(sent.attachment_ids, ["upload-id"]);
  assert.equal(sent.message, "请阅读附件。");
  const preview = () => [...document.querySelectorAll("button")].find(button => button.textContent === "查看图片");
  await act(async () => preview().click());
  assert.match(document.querySelector('[role="alert"]').textContent, /完整性校验失败/);
  assert.equal(document.querySelector('[role="dialog"]'), null);
  await act(async () => preview().click());
  assert.ok(document.querySelector('[role="dialog"] img'));
  assert.equal(document.querySelector('[role="alert"]'), null);
});
