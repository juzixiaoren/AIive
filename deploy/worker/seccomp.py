"""Extend Docker's default allowlist for Bubblewrap in the AIive backend container."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def worker_profile(default: dict) -> dict:
    if default.get("defaultAction") != "SCMP_ACT_ERRNO":
        raise ValueError("Expected Docker's default-deny seccomp profile")
    # Mount operations are additionally confined by the executable AppArmor profile.
    namespace_flags = 0x7E020000
    clone_newuser = 0x10000000
    return {**default, "syscalls": [*default["syscalls"],
        {"names": ["mount", "umount2", "pivot_root"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["unshare"], "action": "SCMP_ACT_ALLOW", "args": [
            {"index": 0, "op": "SCMP_CMP_MASKED_EQ", "value": 0xFFFFFFFF ^ namespace_flags, "valueTwo": 0},
        ]},
        {"names": ["clone"], "action": "SCMP_ACT_ALLOW", "args": [
            {"index": 0, "op": "SCMP_CMP_MASKED_EQ", "value": clone_newuser, "valueTwo": clone_newuser},
        ]},
    ]}


if __name__ == "__main__":
    base = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(json.dumps(worker_profile(base), indent=2))
