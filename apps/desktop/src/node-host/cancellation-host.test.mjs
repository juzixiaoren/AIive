import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fork } from "node:child_process";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { stableStringify } from "./journal.mjs";

// Only the WebSocket transport is replaced. client.mjs runs real scope checks,
// subprocess execution, cancellation handling and the persistent Journal.
async function host(directory) {
  const wrapper = path.join(directory, "transport.mjs");
  await fs.writeFile(wrapper, `
    let socket;
    globalThis.WebSocket = class extends EventTarget {
      static OPEN = 1;
      readyState = 1;
      constructor() { super(); socket = this; queueMicrotask(() => this.dispatchEvent(new Event('open'))); }
      send(value) { process.send(JSON.parse(value)); }
      close() { this.readyState = 3; this.dispatchEvent(new Event('close')); }
    };
    process.on('message', value => socket.dispatchEvent(new MessageEvent('message', {data: JSON.stringify(value)})));
    await import(${JSON.stringify(new URL("./client.mjs", import.meta.url).href)});
  `);
  const child = fork(wrapper, [], {
    env: { ...process.env, AIIVE_AUTH_ENABLED: "false", AIIVE_DESKTOP_NODE_ID: "test-node",
      AIIVE_DESKTOP_JOURNAL_PATH: path.join(directory, "journal.json") },
    stdio: ["ignore", "ignore", "inherit", "ipc"],
  });
  const messages = [];
  child.on("message", value => messages.push(value));
  async function wait(type, predicate = () => true) {
    const deadline = Date.now() + 10000;
    while (Date.now() < deadline) {
      const index = messages.findIndex(value => value.type === type && predicate(value.data));
      if (index >= 0) return messages.splice(index, 1)[0].data;
      assert.equal(child.exitCode, null, "host exited before replying");
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    throw new Error(`host did not send ${type}`);
  }
  await wait("hello");
  return { child, wait, send: value => child.send(value), async stop() {
    if (child.exitCode !== null) return;
    await new Promise(resolve => { child.once("exit", resolve); child.kill(); });
  } };
}

test("Worker can use the desktop without an assigned workspace", async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "aiive-no-workspace-"));
  const node = await host(directory);
  const scope = { capability_policy: "unified", allowed_capabilities: [], allow_secrets: true };
  async function run(capability_id, path_parameters, params) {
    const id = crypto.randomUUID();
    node.send({ type: "operation.request", data: {
      request_id: id, action_id: id, run_id: "run", task_id: "default", idempotency_key: id,
      arguments_hash: crypto.createHash("sha256").update(stableStringify(params)).digest("hex"),
      fencing_token: id, capability_id, params, path_parameters, preconditions: {}, scope,
    } });
    const receipt = await node.wait("operation.result", value => value.action_id === id);
    assert.equal(receipt.status, "committed", receipt.error);
    return receipt.result;
  }
  try {
    const info = await run("desktop_system_info", [], {});
    const initial = await run("desktop_exec", ["cwd"], { command: "echo ready" });
    assert.equal(initial.exit_code, 0);
    assert.equal(initial.cwd, info.home_directory);
    const file = path.join(directory, "test.txt");
    await run("desktop_fs_write_text", ["path"], { path: file, content: "first" });
    await run("desktop_fs_edit_text", ["path"], { path: file, old_text: "first", new_text: "done" });
    const check = await run("desktop_exec", ["cwd"], {
      command: process.platform === "win32" ? "type test.txt" : "cat test.txt", cwd: directory,
    });
    assert.equal(check.stdout, "done");
    assert.equal(check.exit_code, 0);
    const sample = path.join(directory, "sample.txt");
    const source = "中😀文\r\nsame\r\nsame\r\n";
    await run("desktop_fs_write_text", ["path"], { path: sample, content: source });
    let content = "";
    let offset = 0;
    do {
      const page = await run("desktop_fs_read_text", ["path"], { path: sample, offset, max_bytes: 5 });
      assert.equal(page.bytes_read, Buffer.byteLength(page.content));
      assert.ok(page.next_offset === null || page.next_offset > offset);
      offset = page.next_offset;
      content += page.content;
    } while (offset !== null);
    assert.equal(content, source);
    const change = await run("desktop_fs_edit_text", ["path"], {
      path: sample, old_text: "中😀文\nsame", new_text: "改\nnew",
    });
    assert.equal(change.replacements, 1);
    assert.equal(await fs.readFile(sample, "utf8"), "改\r\nnew\r\nsame\r\n");
    const listing = await run("desktop_fs_list", ["path"], { path: directory, limit: 1 });
    assert.equal(listing.next_offset, 1);
    const more = await run("desktop_fs_list", ["path"], { path: directory, offset: listing.next_offset });
    assert.notEqual(listing.entries[0].name, more.entries[0].name);
    assert.equal(more.next_offset, null);
  } finally {
    await node.stop();
    await fs.rm(directory, { recursive: true, force: true });
  }
});

test("desktop project edits, searches and delivers a Go source file", async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "aiive-project-"));
  const node = await host(directory);
  const project = path.join(directory, "用户项目");
  async function run(capability_id, params, failedWith) {
    const id = crypto.randomUUID();
    node.send({ type: "operation.request", data: {
      request_id: id, action_id: id, run_id: "run", task_id: "project", idempotency_key: id,
      arguments_hash: crypto.createHash("sha256").update(stableStringify(params)).digest("hex"),
      fencing_token: id, capability_id, params, preconditions: {},
      path_parameters: ["desktop_fs_copy", "desktop_fs_move"].includes(capability_id)
        ? ["source", "destination"] : capability_id === "desktop_exec" ? ["cwd"] : ["path"],
      scope: { capability_policy: "unified", allowed_roots: [project] },
    } });
    const receipt = await node.wait("operation.result", value => value.action_id === id);
    assert.equal(receipt.status, failedWith ? "failed" : "committed", receipt.error);
    if (failedWith) assert.equal(receipt.result.error_type, failedWith);
    return receipt.result;
  }
  try {
    const file = path.join(project, "main.go");
    await run("desktop_fs_mkdir", { path: project });
    assert.equal((await run("desktop_fs_stat", { path: file })).exists, false);
    await run("desktop_fs_read_text", { path: path.join(project, "unknown.txt") }, "ENOENT");
    const journal = JSON.parse(await fs.readFile(path.join(directory, "journal.json"), "utf8"));
    assert.ok(journal.entries.some(entry => entry.status === "failed" && entry.error_type === "ENOENT"));
    await run("desktop_fs_write_text", { path: file, content: 'package main\nfunc main(){println("hello")}\n' });
    const before = await run("desktop_fs_stat", { path: file });
    assert.equal(before.exists, true);
    assert.match(before.mtime_ns, /^[0-9]+$/);
    assert.match(before.file_id, /^[0-9]+:[0-9]+$/);
    await run("desktop_fs_edit_text", { path: file, old_text: "hello", new_text: "$& world" });
    const after = await run("desktop_fs_stat", { path: file });
    assert.notEqual(after.size, before.size);
    if (!spawnSync("gofmt", ["-h"]).error) {
      const formatted = await run("desktop_exec", { cwd: project, command: "gofmt -w main.go" });
      assert.equal(formatted.exit_code, 0, formatted.stderr);
    }
    const found = await run("desktop_fs_search", { path: project, query: "MAIN.GO" });
    assert.deepEqual(found.matches, [await fs.realpath(file)]);
    const references = await run("desktop_fs_search", { path: project, query: "println", mode: "content" });
    assert.equal(references.matches.length, 1);
    assert.match(references.matches[0].preview, /println/);
    const copied = path.join(project, "copied.go");
    const moved = path.join(project, "moved.go");
    await run("desktop_fs_copy", { source: file, destination: copied });
    await run("desktop_fs_move", { source: copied, destination: moved });
    assert.equal(await fs.readFile(moved, "utf8"), await fs.readFile(file, "utf8"));
    await assert.rejects(fs.stat(copied), { code: "ENOENT" });
    await run("desktop_fs_copy", { source: moved, destination: path.join(directory, "denied.go") },
      "scope_path_denied");
    await run("desktop_fs_move", { source: path.join(directory, "outside.go"), destination: copied },
      "scope_path_denied");
    await run("desktop_fs_write_text", { path: copied, content: "one\none\n" });
    await run("desktop_fs_edit_text", { path: copied, old_text: "one", new_text: "two" }, "ambiguous_old_text");
    assert.equal(await fs.readFile(copied, "utf8"), "one\none\n");
    const replaced = await run("desktop_fs_edit_text", {
      path: copied, old_text: "one", new_text: "two", replace_all: true,
    });
    assert.equal(replaced.replacements, 2);
    await run("desktop_fs_write_text", { path: path.join(project, "node_modules", "lib.js"), content: "two" });
    const search = { path: project, mode: "content", query: "two", limit: 1 };
    const first = await run("desktop_fs_search", search);
    const next = await run("desktop_fs_search", { ...search, offset: first.next_offset });
    assert.equal(first.matches[0].line, 1);
    assert.equal(next.matches[0].line, 2);
    assert.equal(next.next_offset, null);
    const complete = await run("desktop_fs_search", { ...search, include_dependencies: true, limit: 10 });
    assert.equal(complete.matches.length, 3);
    const delivery = await run("desktop_fs_deliver", { path: found.matches[0] });
    assert.deepEqual(Buffer.from(delivery.artifacts[0].content_base64, "base64"), await fs.readFile(file));
    assert.match(await fs.readFile(file, "utf8"), /\$& world/);
  } finally {
    await node.stop();
    await fs.rm(directory, { recursive: true, force: true });
  }
});

test("real Node host stops a running process and preserves UNKNOWN across restart", { timeout: 30000 }, async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "aiive-cancel-host-"));
  let node;
  try {
    node = await host(directory);
    const params = { command: 'node -e "require(\'fs\').writeFileSync(\'started.txt\',\'1\');setTimeout(function(){},30000)"', cwd: directory };
    const request = {
      action_id: "action", request_id: "action", task_id: "task", run_id: "run",
      idempotency_key: "idem", arguments_hash: crypto.createHash("sha256").update(stableStringify(params)).digest("hex"),
      capability_id: "desktop_exec", path_parameters: ["cwd"], params, preconditions: {}, fencing_token: "fence", timeout_seconds: 30,
      scope: { allowed_capabilities: ["desktop_exec"], allowed_roots: [directory], allow_secrets: false },
    };
    node.send({ type: "operation.request", data: request });
    await node.wait("operation.ack", value => value.status === "started");
    const marker = path.join(directory, "started.txt");
    const deadline = Date.now() + 10000;
    while (true) {
      try { await fs.stat(marker); break; } catch {
        if (Date.now() >= deadline) throw new Error("process did not start");
        await new Promise(resolve => setTimeout(resolve, 10));
      }
    }
    const cancel = { action_id: "action", request_id: "action", fencing_token: "stale" };
    node.send({ type: "operation.cancel", data: cancel });
    assert.equal((await node.wait("operation.cancel.result")).status, "identity_mismatch");
    node.send({ type: "operation.cancel", data: { ...cancel, fencing_token: "fence" } });
    assert.equal((await node.wait("operation.cancel.result")).status, "requested");
    assert.equal((await node.wait("operation.result")).status, "unknown");
    const journal = JSON.parse(await fs.readFile(path.join(directory, "journal.json"), "utf8"));
    assert.equal(journal.entries[0].status, "unknown");
    assert.ok(journal.entries[0].cancel_requested_at);
    await node.stop();
    await fs.unlink(marker);
    node = await host(directory);
    node.send({ type: "operation.request", data: request });
    const replay = await node.wait("operation.result");
    assert.equal(replay.status, "unknown");
    assert.match(replay.error, /execution_unknown_in_journal/);
    await assert.rejects(fs.stat(marker), { code: "ENOENT" });
  } finally {
    if (node) await node.stop();
    await fs.rm(directory, { recursive: true, force: true });
  }
});
