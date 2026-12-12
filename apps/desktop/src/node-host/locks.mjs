import os from "node:os";
import path from "node:path";


const READ_ONLY_CAPABILITIES = new Set([
  "desktop_system_info", "desktop_fs_stat", "desktop_fs_list", "desktop_fs_search",
  "desktop_fs_read_text", "desktop_fs_read_binary",
]);

function normalized(value) {
  const resolved = path.resolve(String(value));
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function within(candidate, root) {
  const relative = path.relative(root, candidate);
  return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative));
}

function pathOperands(request) {
  if (!Array.isArray(request.path_parameters)) throw new Error("scope_path_definition_required");
  return request.path_parameters.flatMap((name) => {
    const value = request.params?.[name] ||
      (request.capability_id === "desktop_exec" && name === "cwd" ? os.homedir() : undefined);
    return typeof value === "string" && value ? [[name, value]] : [];
  });
}

export function assertTaskScope(request) {
  const scope = request.scope && typeof request.scope === "object" ? request.scope : {};
  const capabilities = new Set(Array.isArray(scope.allowed_capabilities) ? scope.allowed_capabilities : []);
  if (scope.capability_policy !== "unified" && !capabilities.has(request.capability_id)) throw new Error("scope_capability_denied");
  if (request.capability_id === "desktop_exec") {
    if (scope.allowed_roots !== undefined && !request.params?.cwd) throw new Error("scope_exec_cwd_required");
    if (request.params?.env && !scope.allow_secrets) throw new Error("scope_secret_environment_denied");
  }
  // TaskScope.as_envelope() no longer requires a workspace. Honor older explicit root lists.
  if (scope.allowed_roots === undefined) return;
  const roots = scope.allowed_roots.map(normalized);
  for (const [name, value] of pathOperands(request)) {
    if (!roots.some((root) => within(normalized(value), root))) throw new Error(`scope_path_denied:${name}`);
  }
}

export async function assertResolvedPathScope(request, fs) {
  const scope = request.scope && typeof request.scope === "object" ? request.scope : {};
  if (scope.allowed_roots === undefined) return;
  const roots = [];
  for (const value of scope.allowed_roots) {
    const lexical = normalized(value);
    try { roots.push(normalized(await fs.realpath(lexical))); }
    catch { roots.push(lexical); }
  }
  for (const [name, value] of pathOperands(request)) {
    const lexical = normalized(value);
    let resolved;
    try { resolved = normalized(await fs.realpath(lexical)); }
    catch (error) {
      if (error?.code !== "ENOENT") throw error;
      let ancestor = path.dirname(lexical);
      while (true) {
        try {
          resolved = normalized(path.join(await fs.realpath(ancestor), path.relative(ancestor, lexical)));
          break;
        } catch (parentError) {
          const parent = path.dirname(ancestor);
          if (parentError.code !== "ENOENT" || parent === ancestor) throw parentError;
          ancestor = parent;
        }
      }
    }
    if (roots.length === 0 || !roots.some((root) => within(resolved, root))) {
      throw new Error(`scope_resolved_path_denied:${name}`);
    }
  }
}

export async function assertPreconditions(request, fs, crypto) {
  const preconditions = request.preconditions && typeof request.preconditions === "object"
    ? request.preconditions : {};
  if (!Object.keys(preconditions).length && !request.params?.expected_sha256) return;
  const rawTarget = pathOperands(request)[0]?.[1];
  const target = rawTarget ? path.resolve(rawTarget) : null;
  if (!target) {
    if (Object.keys(preconditions).length) throw new Error("precondition_path_required");
    return;
  }
  if (Object.keys(preconditions).some(key => !["exists", "sha256", "size", "mtime_ns", "file_id"].includes(key)))
    throw new Error("precondition_unsupported_field");
  let exists = true;
  try { await fs.lstat(target); } catch (error) {
    if (error?.code === "ENOENT") exists = false;
    else throw error;
  }
  if (preconditions.exists === true && !exists) throw new Error("precondition_missing_path");
  if (preconditions.exists === false && exists) throw new Error("precondition_path_already_exists");
  if (!exists && ["size", "mtime_ns", "file_id"].some(key => preconditions[key] !== undefined))
    throw new Error("precondition_metadata_requires_path");
  if (exists) {
    const stat = await fs.stat(target, { bigint: true });
    if (preconditions.size !== undefined) {
      let expected;
      try { expected = BigInt(preconditions.size); }
      catch { throw new Error("precondition_size_invalid"); }
      if (stat.size !== expected) throw new Error("precondition_size_changed");
    }
    if (preconditions.mtime_ns !== undefined) {
      let expected;
      try { expected = BigInt(preconditions.mtime_ns); }
      catch { throw new Error("precondition_mtime_invalid"); }
      if (stat.mtimeNs !== expected) throw new Error("precondition_mtime_changed");
    }
    if (
      preconditions.file_id !== undefined
      && String(preconditions.file_id) !== `${stat.dev}:${stat.ino}`
    ) {
      throw new Error("precondition_file_id_changed");
    }
  }
  const expected = preconditions.sha256 || request.params.expected_sha256;
  if (expected) {
    if (!exists) throw new Error("precondition_sha256_requires_file");
    const content = await fs.readFile(target);
    const actual = crypto.createHash("sha256").update(content).digest("hex");
    if (actual.toLowerCase() !== String(expected).toLowerCase()) {
      throw new Error("precondition_sha256_changed");
    }
  }
}

export class NodeResourceLeaseManager {
  constructor() {
    this.owners = new Map();
  }

  keys(request) {
    const keys = [];
    if (!READ_ONLY_CAPABILITIES.has(request.capability_id)) {
      for (const [, value] of pathOperands(request)) keys.push(`path:${normalized(value)}`);
    }
    if (/(gui|foreground|screen|keyboard|mouse)/.test(request.capability_id)) keys.push("gui:foreground");
    return [...new Set(keys)].sort();
  }

  async withLease(request, callback) {
    const keys = this.keys(request);
    for (const key of keys) {
      const owner = this.owners.get(key);
      if (owner && owner !== request.action_id) throw new Error(`resource_busy:${key}`);
    }
    for (const key of keys) this.owners.set(key, request.action_id);
    try { return await callback(); }
    finally {
      for (const key of keys) if (this.owners.get(key) === request.action_id) this.owners.delete(key);
    }
  }
}
