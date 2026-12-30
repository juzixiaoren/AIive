import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import { test } from "node:test";
import ts from "typescript";

const cache = new Map();
function moduleUrl(file) {
  if (cache.has(file.href)) return cache.get(file.href);
  let source = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
  // Supply only the build-time backend address; the production chat transport stays intact.
  source = source.replace(
    "import.meta.env.VITE_AIIVE_API_BASE_URL",
    JSON.stringify("https://api.example"),
  );
  source = source.replace(/from\s+(['"])([^'"]+)\1/g, (_, quote, specifier) => {
    const target = specifier.startsWith(".")
      ? moduleUrl(new URL(`${specifier}.ts`, file))
      : pathToFileURL(createRequire(file).resolve(specifier)).href;
    return `from ${JSON.stringify(target)}`;
  });
  const url = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
  cache.set(file.href, url);
  return url;
}
const load = (path) => import(moduleUrl(new URL(path, import.meta.url)));
const { WorkClient } = await load("../../shared/work/client.ts");
const { WorkController, mergeTimeline } = await load(
  "../../shared/work/controller.ts",
);
const { workCardsFrom } = await load("../../shared/work/types.ts");
const { performAttention, validatePlan } = await load(
  "../../shared/work/operations.ts",
);
const { downloadVerified, safeFilename, canPreview, CHUNK_BYTES } = await load(
  "../../shared/work/files.ts",
);
const { prepareNativeFile } = await load(
  "../../apps/android/src/work/nativeFiles.ts",
);
const { subscribeThread } = await load("../../shared/work/connection.ts");
const androidChat = await load("../../apps/android/src/api/chat.ts");
const webChat = await load("../src/api/chat.ts");
const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
const metadata = (bytes) => ({
  id: "file",
  name: "../危険\\report.txt",
  mime_type: "text/plain",
  content_size: bytes.length,
  content_hash: sha(bytes),
});
const json = (data) =>
  new Response(JSON.stringify(data), {
    headers: { "Content-Type": "application/json" },
  });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
test("timeline requests fit the server pagination contract", async () => {
  const client = new WorkClient(async (path) => {
    const url = new URL(path, "https://api.example/");
    const limit = Number(url.searchParams.get("limit"));
    assert.ok(limit >= 1 && limit <= 50);
    assert.equal(url.searchParams.get("after_sequence"), "42");
    return json({ items: [], next_sequence: 42, has_more: false });
  });
  await client.timeline("task", 42);
});
test("resuming sends the version and confirmations", async () => {
  const bodies = [];
  const api = new WorkClient(async (path, init) => {
    assert.equal(path, "agent-tasks/a%2Fb/resume");
    bodies.push(JSON.parse(init.body));
    return json({});
  });
  await api.resume("a/b", 7, []);
  await api.resume("a/b", 8, ["approval:1"]);
  assert.deepEqual(bodies, [
    { version: 7, confirmations: [] },
    { version: 8, confirmations: ["approval:1"] },
  ]);
});
const view = (id) => ({
  task: { task_id: id },
  timeline: [{ id: "1", sequence: 1, title: "old" }],
  last_sequence: 5,
  truncated: { timeline: true },
});

test("distinct delegation cards restore once and never adopt reminder task IDs", () => {
  const card = {
    card_type: "agent_task_created",
    title: "Research",
    resource_refs: { task_id: "work" },
    payload_preview: { status: "queued" },
  };
  assert.deepEqual(
    workCardsFrom([
      card,
      card,
      { ...card, card_type: "task_created" },
      { ...card, resource_refs: {} },
    ]).map((c) => c.taskId),
    ["work"],
  );
});

test("every public operation uses the existing API; question rejection is step-scoped", async () => {
  const requests = [];
  const api = new WorkClient(async (path, init) => {
    requests.push([path, init?.body ? JSON.parse(init.body) : null]);
    return json({});
  });
  for (const bucket of ["attention", "active", "waiting", "ended"])
    await api.inbox(bucket, "cursor");
  await api.view("a/b");
  await api.timeline("a/b", 42);
  await performAttention(
    api,
    "task",
    {
      kind: "action_approval",
      approval_id: "ap",
      allowed_actions: ["approve", "deny"],
    },
    "deny",
  );
  await performAttention(
    api,
    "task",
    {
      kind: "goal_step_approval",
      step_id: "step",
      allowed_actions: ["approve_step"],
    },
    "approve_step",
  );
  await performAttention(
    api,
    "task",
    {
      kind: "goal_step_start",
      step_id: "step",
      allowed_actions: ["start_step"],
    },
    "start_step",
  );
  for (const intent of ["answer", "modify_plan", "reject"])
    await performAttention(
      api,
      "task",
      {
        kind: "goal_question",
        step_id: "step",
        question_id: "q",
        allowed_actions: [intent],
      },
      intent,
      "answer",
      { summary: "new" },
    );
  await api.input("task", "extra");
  await api.continueWork("a/b", "request", "Revise the risk section", ["artifact"], ["evidence"]);
  await api.cancel("task");
  for (const action of [
    "confirm",
    "modify",
    "reject",
    "pause",
    "resume",
    "end",
  ])
    await api.goal("task", action);
  assert.ok(requests.some(([p]) => p === "agent-tasks/a%2Fb/work-view"));
  assert.deepEqual(requests.find(([p]) => p === "agent-tasks/a%2Fb/continuations")[1], {
    request_id: "request", instruction: "Revise the risk section",
    artifact_ids: ["artifact"], evidence_ids: ["evidence"],
  });
  assert.ok(requests.some(([p]) => p.endsWith("after_sequence=42&limit=50")));
  assert.deepEqual(requests.find(([p]) => p === "approval/respond")[1], {
    approval_id: "ap",
    action: "deny",
  });
  const questions = requests.filter(([p]) => p.endsWith("/questions/answer"));
  assert.deepEqual(
    questions.map(([, body]) => body.intent),
    ["answer", "modify_plan", "reject"],
  );
  assert.ok(
    questions.every(
      ([, body]) => body.question_id === "q" && body.step_id === "step",
    ),
  );
  assert.throws(() =>
    performAttention(
      api,
      "task",
      { kind: "goal_question", allowed_actions: [] },
      "reject",
    ),
  );
});

test("plan validation rejects cycles and missing dependency IDs", () => {
  const plan = {
    summary: "goal",
    timezone: "Asia/Shanghai",
    steps: [
      { id: "a", title: "a", depends_on: ["b"] },
      { id: "b", title: "b", depends_on: ["a"] },
    ],
  };
  assert.throws(() => validatePlan(plan), /循环/);
  assert.throws(
    () => validatePlan({ ...plan, steps: [plan.steps[0]] }),
    /不存在/,
  );
});

test("refresh serializes duplicate signals, follows raw high water, and removes forgotten cache", async () => {
  let calls = 0,
    active = 0,
    max = 0,
    forgotten = false;
  const after = [];
  const api = {
    inbox: async () => {
      calls++;
      active++;
      max = Math.max(active, max);
      await tick();
      active--;
      return { items: [], next_cursor: null, has_more: false };
    },
    view: async (id) => ({
      ...view(id),
      timeline: forgotten ? [] : view(id).timeline,
    }),
    timeline: async (_id, cursor) => {
      after.push(cursor);
      return { items: [], next_sequence: cursor + 1, has_more: cursor === 5 };
    },
  };
  const store = new WorkController(api);
  store.select("task");
  await Promise.all([store.refresh(), store.refresh(), store.refresh()]);
  assert.equal(max, 1);
  assert.ok(calls <= 2);
  assert.deepEqual(after.slice(0, 2), [5, 6]);
  assert.equal(store.state.timeline.length, 1);
  forgotten = true;
  await store.refresh();
  assert.deepEqual(store.state.timeline, []);
  assert.equal(
    mergeTimeline([{ sequence: 1 }], [{ sequence: 1 }, { sequence: 2 }]).length,
    2,
  );
});

test("selection races and paginated duplicate items cannot cross tasks or buckets", async () => {
  let resolve;
  const gate = new Promise((r) => {
    resolve = r;
  });
  let count = 0;
  const store = new WorkController({
    inbox: async (_bucket, cursor) => {
      if (++count === 1) await gate;
      return {
        items: [{ task_id: cursor ? "b" : "a" }, { task_id: "a" }],
        next_cursor: cursor ? null : "next",
        has_more: !cursor,
      };
    },
    view: async (id) => view(id),
    timeline: async () => ({ items: [], next_sequence: 5, has_more: false }),
  });
  const inbox = store.refresh();
  store.select("old");
  await tick();
  store.select("new");
  resolve();
  await inbox;
  await tick();
  assert.equal(store.state.view.task.task_id, "new");
  await store.more();
  store.select("b");
  await tick();
  assert.equal(store.state.view.task.task_id, "b");
  assert.deepEqual(
    store.state.items.map((i) => i.task_id),
    ["a", "b"],
  );
  store.dispose();
  await store.refresh();
  assert.equal(count, 2);
});

test("detail and incremental timeline render while the inbox is pending", async () => {
  let finishInbox;
  const inbox = new Promise(resolve => { finishInbox = resolve; });
  const deltaCalls = [];
  const store = new WorkController({
    inbox: () => inbox,
    view: async id => view(id),
    timeline: async (id, after) => {
      deltaCalls.push([id, after]);
      return { items: [{ id: "6", sequence: 6 }], next_sequence: 6, has_more: false };
    },
  });
  store.select("task");
  const refresh = store.refresh();
  await tick();
  assert.equal(store.state.view.task.task_id, "task");
  assert.deepEqual(store.state.timeline.map(row => row.sequence), [1, 6]);
  assert.deepEqual(deltaCalls, [["task", 5]]);
  assert.equal(store.state.detailLoading, false);
  assert.equal(store.state.inboxLoading, true);
  finishInbox({ items: [{ task_id: "task" }], next_cursor: null, has_more: false });
  await refresh;
  assert.equal(store.state.items[0].task_id, "task");
  assert.equal(store.state.inboxLoading, false);
});

test("inbox and a newly selected detail can render while the previous detail is pending", async () => {
  let finishOld;
  const old = new Promise(resolve => { finishOld = resolve; });
  const deltaCalls = [];
  const store = new WorkController({
    inbox: async () => ({ items: [{ task_id: "new" }], next_cursor: null, has_more: false }),
    view: id => id === "old" ? old : Promise.resolve(view(id)),
    timeline: async (id, after) => {
      deltaCalls.push([id, after]);
      return { items: [], next_sequence: after, has_more: false };
    },
  });
  await store.refresh();
  store.select("old");
  await tick();
  assert.equal(store.state.items[0].task_id, "new");
  assert.equal(store.state.inboxLoading, false);
  assert.equal(store.state.detailLoading, true);
  store.select("new");
  await tick();
  assert.equal(store.state.view.task.task_id, "new");
  finishOld(view("old"));
  await tick();
  assert.equal(store.state.view.task.task_id, "new");
  assert.deepEqual(deltaCalls, [["new", 5]]);
});

test("work_changed is invalidation only; duplicates and stale versions do not refresh again", async () => {
  let reads = 0;
  const store = new WorkController({
    inbox: async () => {
      reads++;
      return { items: [], next_cursor: null, has_more: false };
    },
  });
  store.invalidate({
    task_id: "task",
    task_version: 2,
    event_sequence: 5,
    title: "untrusted",
  });
  await store.refresh();
  const before = reads;
  store.invalidate({ task_id: "task", task_version: 2, event_sequence: 5 });
  store.invalidate({ task_id: "task", task_version: 1, event_sequence: 4 });
  await tick();
  assert.equal(reads, before);
  assert.equal(store.state.view, null);
  store.invalidate({ task_id: "task", task_version: 3, event_sequence: 5 });
  await tick();
  assert.equal(reads, before + 1);
});

function chunkFetch(bytes, step = 700003, override = () => ({})) {
  const offsets = [];
  return {
    offsets,
    fetch: async (path) => {
      const query = new URL(`https://local/${path}`).searchParams;
      assert.equal(Number(query.get("max_bytes")), CHUNK_BYTES);
      const offset = Number(query.get("offset"));
      offsets.push(offset);
      const part = bytes.subarray(
        offset,
        Math.min(offset + step, bytes.length),
      );
      return new Response(part, {
        headers: {
          "X-AIive-Content-Hash": sha(bytes),
          "X-AIive-Next-Offset": String(offset + part.length),
          "X-AIive-Truncated": String(offset + part.length < bytes.length),
          ...override(offset),
        },
      });
    },
  };
}
test("artifact and evidence downloads advance by actual bytes and verify complete SHA256", async () => {
  const bytes = Buffer.alloc(CHUNK_BYTES * 2 + 91, 135);
  for (const kind of ["artifacts", "evidence"]) {
    const { fetch, offsets } = chunkFetch(bytes);
    const output = [];
    await downloadVerified(
      fetch,
      "t",
      kind,
      metadata(bytes),
      createHash("sha256"),
      {
        write: async (chunk) => output.push(chunk),
        abort: async () => assert.fail("unexpected abort"),
      },
    );
    assert.deepEqual(offsets, [0, 700003, 1400006]);
    assert.deepEqual(Buffer.concat(output), bytes);
  }
});
test("zero-length file is verified and unsafe types cannot be previewed", async () => {
  const bytes = Buffer.alloc(0),
    { fetch } = chunkFetch(bytes);
  await downloadVerified(
    fetch,
    "t",
    "artifacts",
    metadata(bytes),
    createHash("sha256"),
    { write: async () => {}, abort: async () => assert.fail() },
  );
  for (const mime_type of [
    "text/html",
    "image/svg+xml",
    "application/javascript",
    "application/octet-stream",
  ])
    assert.equal(canPreview({ ...metadata(bytes), mime_type }), false);
  for (const name of [
    "../../secret",
    "..\\..\\secret",
    "/tmp/file",
    "CON.txt",
    "NUL",
    "\u202eabc",
    "...",
    "a\r\nb",
  ])
    assert.ok(
      !/[\\/\r\n\u202e]/.test(safeFilename(name)) &&
        !/^\.+$/.test(safeFilename(name)),
    );
});
test("corruption, missing headers, stalled offsets, oversized chunks and network failure abort the sink", async () => {
  const bytes = Buffer.from("content");
  const cases = [
    async () => new Response(bytes),
    chunkFetch(bytes, 3, () => ({ "X-AIive-Next-Offset": "0" })).fetch,
    chunkFetch(bytes, 3, () => ({ "X-AIive-Truncated": "false" })).fetch,
    async () => {
      throw new Error("offline");
    },
    chunkFetch(Buffer.alloc(CHUNK_BYTES + 1), CHUNK_BYTES + 1).fetch,
    async () =>
      new Response(Buffer.from("corrupt"), {
        headers: {
          "X-AIive-Content-Hash": sha(bytes),
          "X-AIive-Next-Offset": "7",
          "X-AIive-Truncated": "false",
        },
      }),
  ];
  for (const fetch of cases) {
    let aborted = false;
    await assert.rejects(
      downloadVerified(
        fetch,
        "t",
        "evidence",
        metadata(bytes),
        createHash("sha256"),
        {
          write: async () => {},
          abort: async () => {
            aborted = true;
          },
        },
      ),
    );
    assert.equal(aborted, true);
  }
});

function nativeStorage() {
  const files = new Map(),
    calls = [];
  const fs = {
    writeFile: async (o) => {
      files.set(`${o.directory}/${o.path}`, Buffer.from(o.data, "base64"));
      calls.push(["write", o]);
    },
    appendFile: async (o) => {
      const key = `${o.directory}/${o.path}`;
      files.set(
        key,
        Buffer.concat([files.get(key), Buffer.from(o.data, "base64")]),
      );
      calls.push(["append", o]);
    },
    deleteFile: async (o) => {
      files.delete(`${o.directory}/${o.path}`);
      calls.push(["delete", o]);
    },
    mkdir: async (o) => {
      calls.push(["mkdir", o]);
    },
    rmdir: async (o) => {
      calls.push(["rmdir", o]);
    },
    copy: async (o) => {
      files.set(
        `${o.toDirectory}/${o.to}`,
        files.get(`${o.directory}/${o.from}`),
      );
      calls.push(["copy", o]);
    },
    getUri: async (o) => ({ uri: `file://cache/${o.path}` }),
    readFile: async (o) => ({
      data: files.get(`${o.directory}/${o.path}`).toString("base64"),
    }),
    checkPermissions: async () => ({ publicStorage: "granted" }),
    requestPermissions: async () => ({ publicStorage: "granted" }),
  };
  return { fs, files, calls };
}
test("native saves verified bytes to Documents and shares a cache URI only after verification", async () => {
  const bytes = Buffer.from("你好，成果"),
    { fs, files, calls } = nativeStorage(),
    shares = [];
  const handle = await prepareNativeFile(
    chunkFetch(bytes, 4).fetch,
    "t",
    "artifacts",
    metadata(bytes),
    undefined,
    undefined,
    fs,
    { share: async (options) => shares.push(options) },
  );
  assert.equal(calls.filter(([type]) => type === "copy").length, 0);
  const path = await handle.save();
  assert.ok(path.startsWith("Documents/AIive/"));
  const copy = calls.find(([type]) => type === "copy")[1];
  assert.equal(copy.toDirectory, "DOCUMENTS");
  assert.ok(!copy.to.includes("../"));
  assert.deepEqual([...files.values()][0], bytes);
  assert.equal(await (await handle.preview()).text(), bytes.toString());
  await handle.share();
  assert.match(shares[0].files[0], /^file:\/\/cache\/aiive-work\//);
  await handle.dispose();
  assert.equal(calls.filter(([type]) => type === "delete").length, 0); // recipient may still read the URI
});
test("native failures clean partial files and never call save or Share", async () => {
  const bytes = Buffer.from("expected"),
    { fs, files, calls } = nativeStorage();
  let shares = 0;
  await assert.rejects(
    prepareNativeFile(
      async () => {
        throw new Error("offline");
      },
      "t",
      "artifacts",
      metadata(bytes),
      undefined,
      undefined,
      fs,
      {
        share: async () => {
          shares++;
        },
      },
    ),
  );
  assert.equal(files.size, 0);
  assert.equal(shares, 0);
  assert.ok(calls.some(([t]) => t === "delete"));
  assert.ok(!calls.some(([t]) => t === "copy"));
});

test("native checksum and mid-download failure remove bytes already written to cache", async () => {
  const bytes = Buffer.from("expected");
  for (const failure of ["network", "hash"]) {
    const { fs, files, calls } = nativeStorage();
    let parts = 0;
    const fetch = async () => {
      if (++parts === 2 && failure === "network") throw new Error("offline");
      const chunk =
        failure === "hash" ? Buffer.from("tampered") : bytes.subarray(0, 4);
      return new Response(chunk, {
        headers: {
          "X-AIive-Content-Hash": sha(bytes),
          "X-AIive-Next-Offset": String(chunk.length),
          "X-AIive-Truncated": String(failure === "network"),
        },
      });
    };
    await assert.rejects(
      prepareNativeFile(
        fetch,
        "t",
        "artifacts",
        metadata(bytes),
        undefined,
        undefined,
        fs,
        { share: async () => assert.fail("unverified sharing") },
      ),
    );
    assert.ok(calls.some(([t]) => t === "append"));
    assert.equal(files.size, 0);
    assert.ok(!calls.some(([t]) => t === "copy"));
  }
});
test("thread reconnect, foreground and online refresh snapshots and dispose releases all sockets", async () => {
  const original = {
    WebSocket: globalThis.WebSocket,
    window: globalThis.window,
    document: globalThis.document,
  };
  const sockets = [];
  class Socket {
    constructor(url) {
      this.url = url;
      sockets.push(this);
    }
    send(message) {
      this.auth = JSON.parse(message);
    }
    close() {
      this.closed = true;
      this.onclose?.({ code: 1000 });
    }
    frame(frame) {
      this.onmessage?.({ data: JSON.stringify(frame) });
    }
  }
  globalThis.WebSocket = Socket;
  globalThis.window = new EventTarget();
  globalThis.document = new EventTarget();
  globalThis.document.hidden = false;
  let snapshots = 0,
    changes = 0;
  try {
    const dispose = subscribeThread(
      "ws://test/ws/thread",
      () => "token",
      (e) => {
        if (e.type === "work_changed") changes++;
      },
      () => snapshots++,
    );
    sockets[0].onopen();
    assert.deepEqual(sockets[0].auth, { type: "auth", access_token: "token" });
    sockets[0].frame({ type: "execution_status" });
    sockets[0].frame({ type: "work_changed" });
    assert.equal(snapshots, 1);
    assert.equal(changes, 1);
    for (const type of ["online", "focus", "aiive:resume"])
      globalThis.window.dispatchEvent(new Event(type));
    globalThis.document.dispatchEvent(new Event("visibilitychange"));
    assert.equal(snapshots, 5);
    assert.equal(sockets.length, 5);
    sockets.at(-1).close();
    await new Promise((resolve) => setTimeout(resolve, 1100));
    assert.equal(sockets.length, 6);
    sockets.at(-1).frame({ type: "execution_status" });
    assert.equal(snapshots, 6);
    dispose();
    const before = sockets.length;
    globalThis.window.dispatchEvent(new Event("online"));
    assert.equal(sockets.length, before);
    assert.ok(sockets.every((s) => s.closed));
  } finally {
    Object.assign(globalThis, original);
  }
});

test("changing Thread subscription leaves both production chat SSE streams running", async () => {
  const original = {
    fetch: globalThis.fetch,
    WebSocket: globalThis.WebSocket,
    window: globalThis.window,
    document: globalThis.document,
    localStorage: globalThis.localStorage,
  };
  class Socket {
    send() {}
    close() {
      this.onclose?.({ code: 1000 });
    }
  }
  globalThis.WebSocket = Socket;
  globalThis.window = new EventTarget();
  globalThis.document = new EventTarget();
  globalThis.localStorage = { getItem: () => "token" };
  const card = {
    card_type: "agent_task_created",
    title: "work",
    resource_refs: { task_id: "task" },
    payload_preview: {},
  };
  try {
    for (const platform of ["web", "android"]) {
      let stream,
        aborted = false;
      const encoder = new TextEncoder(),
        tokens = [],
        signal = new AbortController();
      globalThis.fetch = async (_url, options) => {
        options.signal.addEventListener("abort", () => {
          aborted = true;
        });
        return new Response(
          new ReadableStream({
            start(controller) {
              stream = controller;
            },
          }),
        );
      };
      const pending =
        platform === "web"
          ? webChat.sendMessageStream(
              "delegate",
              "thread",
              () => {},
              (token) => tokens.push(token),
              () => {},
              () => {},
              assert.fail,
              signal.signal,
            )
          : androidChat.streamMessage(
              "delegate",
              "thread",
              { onStarted() {}, onToken: (token) => tokens.push(token) },
              signal.signal,
            );
      await tick();
      stream.enqueue(
        encoder.encode(
          'event: started\ndata: {"thread_id":"thread","turn_record_id":"turn"}\n\nevent: token\ndata: {"text":"working"}\n\n',
        ),
      );
      await tick();
      const unsubscribe = androidChat.subscribeThreadEvents("thread", () => {});
      unsubscribe(); // Work page takes over Thread; only unmount/logout should abort a chat stream.
      const unsubscribeWork = subscribeThread(
        "wss://api.example/ws/thread",
        () => "token",
        () => {},
        () => {},
      );
      stream.enqueue(
        encoder.encode(
          `event: done\ndata: ${JSON.stringify({ thread_id: "thread", trace_id: "trace", reply: "delegated", action_cards: [card, card], pending_operations: [] })}\n\n`,
        ),
      );
      stream.close();
      const result = await pending;
      unsubscribeWork();
      assert.deepEqual(tokens, ["working"]);
      assert.equal(aborted, false);
      assert.equal(
        platform === "web"
          ? workCardsFrom(result.action_cards).length
          : result.workCards.length,
        1,
      );
    }
  } finally {
    Object.assign(globalThis, original);
  }
});


test("both chat transports submit issued attachment IDs and a stable turn key", async () => {
  const previousFetch = globalThis.fetch;
  const sent = [];
  globalThis.fetch = async (_url, init) => {
    sent.push(JSON.parse(init.body));
    return new Response('event: done\ndata: {"reply":"ok","thread_id":"thread","trace_id":"trace"}\n\n', { headers: { "Content-Type": "text/event-stream" } });
  };
  try {
    const noop = () => {};
    await webChat.sendMessageStream("question", "thread", noop, noop, noop, noop, noop, undefined, ["issued-id"], "stable-key");
    await androidChat.streamMessage("question", "thread", { onStarted: noop, onToken: noop }, new AbortController().signal, ["issued-id"], "stable-key");
    assert.deepEqual(sent, [0, 1].map(() => ({ message: "question", thread_id: "thread", attachment_ids: ["issued-id"], turn_id: "stable-key", timezone: Intl.DateTimeFormat().resolvedOptions().timeZone })));
  } finally { globalThis.fetch = previousFetch; }
});


test("work snapshots isolate inbox/view/timeline failures", async () => {
  for (const failure of ["view404", "viewNetwork", "inbox", "both", "timeline"]) {
    const store = new WorkController({
      inbox: async () => { if (["inbox", "both"].includes(failure)) throw new Error("inbox failed"); return { items: [{ task_id: "fresh" }], next_cursor: null, has_more: false }; },
      view: async id => { if (["view404", "viewNetwork", "both"].includes(failure)) throw new Error(failure); return view(id); },
      timeline: async () => { if (failure === "timeline") throw new Error("timeline failed"); return { items: [], has_more: false, next_sequence: 5 }; },
    });
    store.state = { ...store.state, items: [{ task_id: "unverified-old" }], view: view("old"), timeline: [{ sequence: 0 }] };
    store.select("selected");
    await store.refresh();
    assert.deepEqual(store.state.items.map(i => i.task_id), ["inbox", "both"].includes(failure) ? [] : ["fresh"]);
    assert.equal(store.state.view?.task.task_id, ["view404", "viewNetwork", "both"].includes(failure) ? undefined : "selected");
    assert.equal(store.state.timeline.length, ["view404", "viewNetwork", "both"].includes(failure) ? 0 : 1);
    assert.equal(Boolean(store.state.inboxError), ["inbox", "both"].includes(failure));
    assert.equal(Boolean(store.state.detailError), failure !== "inbox");
    store.dispose();
  }
});

test("execution completion resnapshots without work_changed and repeated idle is inert", async () => {
  const original = { WebSocket: globalThis.WebSocket, window: globalThis.window, document: globalThis.document };
  const sockets = [];
  class Socket { constructor() { sockets.push(this); } close() {} send() {} frame(state) { this.onmessage({ data: JSON.stringify({ type: "execution_status", data: { state } }) }); } }
  globalThis.WebSocket = Socket; globalThis.window = new EventTarget(); globalThis.document = new EventTarget(); globalThis.document.hidden = false;
  let reads = 0, forgotten = false;
  const store = new WorkController({ inbox: async () => { reads++; return { items: forgotten ? [] : [{ task_id: "old" }], has_more: false, next_cursor: null }; } });
  const dispose = subscribeThread("ws://test", () => "credential", () => {}, () => { void store.refresh(); });
  try {
    sockets[0].frame("running"); await store.refresh(); const baseline = reads;
    sockets[0].frame("busy"); sockets[0].frame("running"); await tick(); assert.equal(reads, baseline);
    forgotten = true; sockets[0].frame("idle"); await tick(); await tick(); assert.deepEqual(store.state.items, []); assert.equal(reads, baseline + 1);
    sockets[0].frame("idle"); await tick(); assert.equal(reads, baseline + 1);
    sockets[0].frame("busy"); sockets[0].frame("idle"); await tick(); assert.equal(reads, baseline + 2);
  } finally { dispose(); store.dispose(); Object.assign(globalThis, original); }
});

test("known context rejection preserves local files and invalidates bound IDs for explicit retry", async () => {
  const { recoverAttachmentDraft } = await load("../../shared/chat/draft.ts");
  const file = { name: "large.pdf" };
  const original = [{ file, progress: 100, attachment: { id: "bound-id" } }];
  const recovered = recoverAttachmentDraft(original);
  assert.equal(recovered[0].file, file);
  assert.equal(recovered[0].attachment, undefined);
  assert.equal(original[0].attachment.id, "bound-id");
  const previous = globalThis.fetch;
  globalThis.fetch = async () => new Response('event: started\ndata: {"thread_id":"thread","turn_record_id":"turn"}\n\nevent: error\ndata: {"code":"context_budget_exceeded","draft_recoverable":true,"status":413}\n\n');
  const noop = () => {};
  try {
    await assert.rejects(webChat.sendMessageStream("draft", "thread", noop, noop, noop, noop, noop), e => e.draftRecoverable === true);
    await assert.rejects(androidChat.streamMessage("draft", "thread", { onStarted: noop, onToken: noop }, new AbortController().signal), e => e.draftRecoverable === true);
  } finally { globalThis.fetch = previous; }
});


test("stale pagination rejection cannot replace a newer authoritative snapshot", async () => {
  let failPage;
  const blocked = new Promise((_resolve, reject) => { failPage = reject; });
  let reads = 0;
  const store = new WorkController({ inbox: async (_bucket, cursor) => {
    if (cursor) return blocked;
    reads++;
    return { items: [{ task_id: `snapshot-${reads}` }], next_cursor: "next", has_more: true };
  } });
  await store.refresh();
  const pagination = store.more();
  await store.refresh();
  failPage(new Error("stale page failed"));
  await pagination;
  assert.equal(store.state.items[0].task_id, "snapshot-2");
  assert.equal(store.state.inboxError, "");
  store.dispose();
});


test("execution idle refresh does not relabel Android chat status as a connection snapshot", () => {
  const original = { WebSocket: globalThis.WebSocket, window: globalThis.window, document: globalThis.document, localStorage: globalThis.localStorage };
  let socket;
  class Socket { constructor() { socket = this; } send() {} close() {} frame(state) { this.onmessage({ data: JSON.stringify({ type: "execution_status", data: { state } }) }); } }
  globalThis.WebSocket = Socket; globalThis.window = new EventTarget(); globalThis.document = new EventTarget(); globalThis.document.hidden = false;
  globalThis.localStorage = { getItem: () => "test-credential" };
  const flags = [];
  const dispose = androidChat.subscribeThreadEvents("thread", (_status, metadata) => flags.push(metadata.initialSnapshot));
  try {
    socket.frame("running"); socket.frame("idle"); socket.frame("idle");
    assert.deepEqual(flags, [true, false, false]);
  } finally { dispose(); Object.assign(globalThis, original); }
});

test("file refresh retains only a contiguous expanded range with current metadata", async () => {
  const files = (high, low, summary) => Array.from({ length: high - low + 1 }, (_, i) => ({ id: String(high - i), summary }));
  let head = 100, revision = 1;
  const api = {
    inbox: async () => ({ items: [], has_more: false }),
    view: async id => ({
      ...view(id), visibility_revision: revision, artifacts: [],
      evidence: files(head, head - 49, `snapshot-${head}`), metadata_cursors: { evidence: String(head - 50) },
    }),
    timeline: async () => ({ items: [], has_more: false }),
    files: async (_id, _kind, cursor) => ({
      visibility_revision: revision, items: files(Number(cursor), Number(cursor) - 9, "older"), next_cursor: String(Number(cursor) - 10),
    }),
  };
  const store = new WorkController(api);
  store.select("work");
  await store.refresh();
  await store.olderFiles("evidence");
  head = 103;
  await store.refresh();
  assert.deepEqual(store.state.view.evidence.map(f => f.id), files(103, 41).map(f => f.id));
  assert.equal(store.state.view.evidence.find(file => file.id === "99").summary, "snapshot-103");
  assert.equal(store.state.view.metadata_cursors.evidence, "40");
  head = 200;
  await store.refresh();
  assert.deepEqual(store.state.view.evidence, files(200, 151, "snapshot-200"));
  assert.equal(store.state.view.metadata_cursors.evidence, "150");
  await store.olderFiles("evidence");
  revision++;
  await store.olderFiles("evidence");
  assert.equal(store.state.view.visibility_revision, revision);
  assert.equal(store.state.view.evidence.length, 50);
});

test("action results reuse complete lists and retrieve only missing pages for this operation", async () => {
  const { actionFiles } = await load("../../shared/work/activity.ts");
  const view = {
    task: { task_id: "task" }, visibility_revision: 2,
    artifacts: [{ action_id: "other" }, { action_id: "op" }],
    evidence: [], metadata_cursors: { evidence: "older" },
  };
  const requests = [];
  const api = new WorkClient(async path => {
    requests.push(path);
    const query = new URL(path, "https://example.test").searchParams;
    assert.equal(query.get("action_id"), "op");
    const next = query.has("cursor");
    return json({ visibility_revision: 2, items: [{ id: next ? "b" : "a", action_id: "op" }], next_cursor: next ? null : "older" });
  });
  assert.deepEqual(await actionFiles(api, view, "op", "artifacts"), [{ action_id: "op" }]);
  assert.equal(requests.length, 0);
  assert.deepEqual((await actionFiles(api, view, "op", "evidence")).map(i => i.id), ["a", "b"]);
  assert.equal(requests.length, 2);
  await assert.rejects(actionFiles(api, { ...view, visibility_revision: 3 }, "op", "evidence"));
});

test("receipt previews surface the error and preserve nested output", async () => {
  const { receiptPreview } = await load("../../shared/work/files.ts");
  const file = { mime_type: "application/json; charset=utf-8" };
  const data = { error: "build failed", details: { stderr: "missing module", exit_code: 1 } };
  const preview = receiptPreview(JSON.stringify(data), file);
  assert.match(preview.text, /build failed[\s\S]*missing module/);
  assert.deepEqual(JSON.parse(preview.full), data);
  assert.deepEqual(receiptPreview("not JSON", file), { text: "not JSON" });
});
