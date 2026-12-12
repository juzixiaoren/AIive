import fs from "node:fs/promises";
import path from "node:path";
import crypto from "node:crypto";

async function readSearchText(file, remaining) {
  if (await fs.realpath(file) !== file) return null;
  const handle = await fs.open(file, "r");
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > Math.min(512 * 1024, remaining)) return null;
    const buffer = Buffer.alloc(stat.size);
    let offset = 0;
    while (offset < buffer.length) {
      const { bytesRead } = await handle.read(buffer, offset, buffer.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    const data = buffer.subarray(0, offset);
    let text = null;
    if (!data.includes(0)) {
      try { text = new TextDecoder("utf-8", { fatal: true }).decode(data); } catch { /* Non-UTF-8 file. */ }
    }
    return { bytes: offset, text };
  } finally {
    await handle.close();
  }
}

const dependencyDirs = new Set([".venv", "node_modules", "__pycache__", ".pytest_cache", ".git"]);

export async function searchFiles({ path: root, query, mode = "name", limit = 80, offset = 0, include_dependencies = false }) {
  const needle = mode === "content" ? query : query.trim().toLowerCase();
  if (!needle) throw new Error("filename_query_required");
  const matches = [];
  const directories = [await fs.realpath(root)];
  const deadline = Date.now() + 10000;
  let scanned = 0;
  let unreadable = 0;
  let skipped = 0;
  let remaining = 16 * 1024 * 1024;
  let found = 0;
  const add = match => {
    if (found++ < offset) return false;
    if (matches.length === limit) return true;
    matches.push(match);
    return false;
  };
  const result = (truncated, reason = "") => ({
    mode, matches, scanned, unreadable, skipped, offset, truncated,
    next_offset: truncated && !reason ? offset + matches.length : null,
    ...(reason ? { reason, instruction: "Narrow the path to a subdirectory or use desktop_exec with git grep." } : {}),
  });
  for (let i = 0; i < directories.length; i++) {
    const directory = directories[i];
    try {
      if (await fs.realpath(directory) !== directory) continue;
      const entries = await fs.readdir(directory, { withFileTypes: true });
      entries.sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0);
      for (const entry of entries) {
        if (++scanned > 20000 || Date.now() >= deadline) return result(true, "scan_limit");
        const file = path.join(directory, entry.name);
        if (entry.isDirectory()) {
          if (include_dependencies || !dependencyDirs.has(entry.name)) directories.push(file);
          else skipped++;
        }
        if (!entry.isFile()) continue;
        if (mode === "content") {
          let item;
          try { item = await readSearchText(file, remaining); }
          catch (error) {
            if (!["EPERM", "EACCES", "ENOENT"].includes(error.code)) throw error;
            unreadable++;
            continue;
          }
          remaining -= item?.bytes ?? 0;
          if (item?.text == null) skipped++;
          else {
            const lines = item.text.split(/\r?\n/);
            for (const [index, line] of lines.entries()) {
              const column = line.indexOf(needle);
              if (column < 0) continue;
              if (add({ path: file, line: index + 1, column: column + 1,
                preview: line.slice(Math.max(0, column - 60), column + 160) })) return result(true);
            }
          }
          if (remaining <= 0) return result(true, "byte_limit");
        } else if (entry.name.toLowerCase().includes(needle)) {
          if (add(file)) return result(true);
        }
      }
    } catch (error) {
      if (i === 0 || !["EPERM", "EACCES", "ENOENT", "ENOTDIR"].includes(error.code)) throw error;
      unreadable++;
    }
  }
  return result(false);
}

export async function deliverFile({ path: filename }) {
  const handle = await fs.open(filename, "r");
  try {
    const before = await handle.stat({ bigint: true });
    if (!before.isFile()) throw new Error("regular_file_required");
    if (before.size > 1048576n) throw new Error("desktop_delivery_limit_1_MiB");
    const bytes = Buffer.alloc(Number(before.size));
    let offset = 0;
    while (offset < bytes.length) {
      const read = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!read.bytesRead) throw new Error("file_changed_during_delivery");
      offset += read.bytesRead;
    }
    const after = await handle.stat({ bigint: true });
    if (after.size !== before.size || after.ctimeNs !== before.ctimeNs) throw new Error("file_changed_during_delivery");
    const name = path.basename(filename);
    return { name, bytes: bytes.length, sha256: crypto.createHash("sha256").update(bytes).digest("hex"),
      artifacts: [{ name, artifact_type: "desktop_file", content_base64: bytes.toString("base64") }] };
  } finally {
    await handle.close();
  }
}
