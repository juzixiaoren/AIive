"""测试 TargetedTestRunner（定向测试运行器）模块。

验证根据变更文件自动选择相关测试的能力，包括映射匹配、去重和空输入处理。
"""

import shutil
from pathlib import Path

from aiive.selfdev.targeted_test_runner import (
    CODING_TEST, GITHUB_SELFDEV_TEST, MCP_PIPELINE_TEST, SELFDEV_FLOW_TEST,
    SUPERVISOR_LIFECYCLE_TEST, TEST_MAPPING, TargetedTestRunner,
)


class TestTargetedTestRunner:
    """测试 TargetedTestRunner 的测试选择和运行功能。"""

    def test_selects_tests_for_memory_changes(self):
        """memory 模块变更应自动选择相关测试。"""
        runner = TargetedTestRunner()
        tests = runner._select_tests(["backend/aiive/memory/memory_store.py"])
        assert len(tests) > 0
        assert any("memory_store" in t for t in tests)

    def test_selects_tests_for_tools_changes(self):
        """tools 模块变更应自动选择相关测试。"""
        runner = TargetedTestRunner()
        tests = runner._select_tests(["backend/aiive/tools/registry.py"])
        assert len(tests) > 0
        assert any("tool_registry" in t for t in tests)

    def test_mcp_installation_and_registration_select_the_protocol_integration_test(self):
        runner = TargetedTestRunner()
        paths = (
            "backend/aiive/mcp/discovery.py",
            "backend/aiive/mcp/bootstrap.py",
            "backend/aiive/tools/builtin_mcp.py",
            "backend/aiive/tools/builtin_tools.py",
            "backend/aiive/tools/registry.py",
            "backend/aiive/tools/tool_validation.py",
            "backend/aiive/api/routes_mcp_install.py",
            "backend/aiive/capability/lifecycle.py",
        )
        for path in paths:
            assert MCP_PIPELINE_TEST in runner._select_tests([path]), path
        assert runner._select_tests(list(paths)).count(MCP_PIPELINE_TEST) == 1
        assert MCP_PIPELINE_TEST not in runner._select_tests(["backend/aiive/tools/builtin_shell.py"])

    def test_all_mapped_tests_exist(self):
        root = Path(__file__).resolve().parents[3]
        mapped = {path for files in TEST_MAPPING.values() for path in files}
        assert [path for path in sorted(mapped) if not (root / path).is_file()] == []

    def test_no_tests_for_frontend_changes(self):
        """前端变更不应对应后端测试。"""
        runner = TargetedTestRunner()
        tests = runner._select_tests(["frontend/src/App.tsx"])
        assert tests == []

    def test_no_tests_for_unknown_path(self):
        """未知路径不应对应任何测试。"""
        runner = TargetedTestRunner()
        tests = runner._select_tests(["some/unknown/file.py"])
        assert tests == []

    def test_changed_file_without_validation_cannot_pass_release_gate(self):
        runner = TargetedTestRunner()
        result = runner.run_for_changed_files(["some/unknown/file.py"])
        assert result["ok"] is False
        assert result["degraded"] is True

    def test_deduplicates_duplicate_mappings(self, tmp_path):
        """相同前缀的多个文件不应导致测试重复。"""
        runner = TargetedTestRunner()
        # 相同前缀不应重复测试文件
        tests = runner._select_tests([
            "backend/aiive/memory/store.py",
            "backend/aiive/memory/gate.py",
        ])
        # 检查无重复
        assert len(tests) == len(set(tests))

    def test_run_for_empty_changed_files(self):
        """空变更列表不得报告测试通过。"""
        runner = TargetedTestRunner()
        result = runner.run_for_changed_files([])
        assert result["ok"] is False
        assert result["status"] == "tests_skipped"
        assert result["degraded"] is True
        assert result["tests_run"] == [] and result["results"] == []
        assert result["passed"] == 0 and result["failed"] == 0

    def test_missing_mapped_test_fails_closed_even_when_another_test_passes(self, tmp_path, monkeypatch):
        runner = TargetedTestRunner(repo_root=tmp_path)
        monkeypatch.setattr(
            runner,
            "_select_tests",
            lambda _files: ["tests/present.py", "tests/missing.py"],
        )
        present = tmp_path / "tests" / "present.py"
        present.parent.mkdir(parents=True)
        present.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

        result = runner.run_for_changed_files(["backend/aiive/example.py"])

        assert result["ok"] is False
        assert result["failed"] == 1
        assert any(item["file"].endswith("missing.py") for item in result["results"])

    def test_coding_and_release_workflows_are_mapped_selectively(self):
        runner = TargetedTestRunner()
        assert CODING_TEST in runner._select_tests(["backend/aiive/task_runtime/runtime.py"])
        assert GITHUB_SELFDEV_TEST in runner._select_tests(["backend/aiive/selfdev/workspace_delivery.py"])
        assert GITHUB_SELFDEV_TEST in runner._select_tests(["backend/aiive/task_runtime/workspace.py"])
        assert SUPERVISOR_LIFECYCLE_TEST in runner._select_tests(["backend/aiive/supervisor/standalone.py"])
        assert SELFDEV_FLOW_TEST in runner._select_tests(["backend/aiive/supervisor/standalone.py"])
        assert SELFDEV_FLOW_TEST not in runner._select_tests(["backend/aiive/memory/memory_store.py"])

    def test_docker_unavailable_defers_candidate_validation(self, tmp_path, monkeypatch):
        (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        monkeypatch.setattr(shutil, "which", lambda name: None)
        result = TargetedTestRunner(tmp_path).run_for_changed_files(["Dockerfile", "compose.yaml"])
        assert result["ok"] is False
        assert result["status"] == "deferred" and result["failed"] == 0 and result["deferred"] == 2
        assert result["missing_capabilities"] == ["docker_cli"]

    def test_mobile_web_and_shared_changes_validate_their_consumers(self, tmp_path, monkeypatch):
        runner = TargetedTestRunner(tmp_path)
        builds = []

        def npm_checks(directory, scripts, *, install):
            assert install and "build" in scripts
            builds.append(directory)
            return [{"file": directory, "result": "failed" if directory == "apps/android" else "passed"}]

        monkeypatch.setattr(runner, "_npm_checks", npm_checks)
        result = runner.run_for_changed_files(["apps/android/src/App.tsx"])
        assert builds == ["apps/android"] and result["status"] == "failed"
        builds.clear()
        result = runner.run_for_changed_files(["shared/work/types.ts", "apps/android/src/App.tsx"])
        assert builds == ["frontend", "apps/android"] and result["status"] == "failed"
        builds.clear()
        monkeypatch.delenv("ANDROID_HOME", raising=False)
        monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
        result = runner.run_for_changed_files(["apps/android/android/app/build.gradle"])
        assert not builds and not result["ok"] and result["missing_capabilities"] == ["android_sdk"]

    def test_native_validation_builds_candidate_sources_in_temporary_project(self, tmp_path, monkeypatch):
        native = tmp_path / "apps/android/android"
        native.mkdir(parents=True)
        (native / "settings.gradle").write_text("candidate")
        monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
        monkeypatch.setattr(shutil, "which", lambda name: name)

        def sync(runner, directory, scripts, *, install):
            assert scripts == ["sync"] and install and runner._repo_root != tmp_path
            (runner._repo_root / directory / "android/settings.gradle").write_text("generated")
            return [{"file": directory, "result": "passed"}]

        def gradle(name, argv, *, cwd, timeout):
            assert cwd != native and (cwd / "settings.gradle").read_text() == "candidate"
            assert ":app:assembleDebug" in argv
            return {"file": name, "result": "failed"}

        runner = TargetedTestRunner(tmp_path)
        monkeypatch.setattr(TargetedTestRunner, "_npm_checks", sync)
        monkeypatch.setattr(runner, "_command", gradle)
        report = runner.run_for_changed_files(["apps/android/package-lock.json"])
        assert report["status"] == "failed" and (native / "settings.gradle").read_text() == "candidate"

    def test_docker_validation_failure_is_distinct_from_missing_buildx(self, tmp_path, monkeypatch):
        runner = TargetedTestRunner(tmp_path)
        monkeypatch.setattr(shutil, "which", lambda name: "docker")
        commands = []

        def command(name, argv, **kwargs):
            commands.append(argv)
            if argv[-1] == "--help" and "compose" in argv:
                return {"result": "passed", "stdout": "--no-env-resolution"}
            return {"file": name, "result": "failed", "stdout": "validation failed"}

        monkeypatch.setattr(runner, "_command", command)
        result = runner.run_for_changed_files(["Dockerfile", "infra/compose.custom.yml"])
        assert result["ok"] is False and result["status"] == "failed"
        assert result["failed"] == 1 and result["deferred"] == 1
        assert result["missing_capabilities"] == ["docker_buildx"]
        assert any(argv[1:5] == ["compose", "-f", "infra/compose.custom.yml", "config"] for argv in commands)



def test_candidate_pytest_does_not_write_cleanup_reports_into_candidate(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    observed = []

    def run(test_files, artifact_dir, *, env):
        root = Path(env["AIIVE_TEST_CLEANUP_REPORT_ROOT"])
        assert root.is_absolute() and not root.is_relative_to(candidate)
        assert root.parent.exists()
        observed.append(root)
        return {"results": []}

    runner = TargetedTestRunner(candidate)
    monkeypatch.setattr(runner, "_run_test_processes", run)
    assert runner._run_tests(["tests/unit/backend/test_health.py"], None) == {"results": []}
    assert not observed[0].parent.exists()


def test_managed_checkout_defers_installs_builds_and_docker(tmp_path, monkeypatch):
    runner = TargetedTestRunner(tmp_path, defer_builds=True)

    def unexpected(*args, **kwargs):
        raise AssertionError("a managed checkout launched an expensive build")

    monkeypatch.setattr(runner, "_spawn", unexpected)
    monkeypatch.setattr(runner, "_android_native_checks", unexpected)
    monkeypatch.setattr(runner, "_npm_checks", unexpected)
    report = runner.run_for_changed_files(["frontend/src/view.ts", "apps/android/package.json", "Dockerfile"])
    assert report["status"] == "deferred"
    assert report["deferred"] == 3 and report["failed"] == 0
    assert report["missing_capabilities"] == ["github_ci"]
