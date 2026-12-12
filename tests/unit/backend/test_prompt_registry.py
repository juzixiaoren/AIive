"""版本化 Markdown Prompt 目录的加载、渲染与审计测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiive.prompts import PromptCatalogError, PromptRegistry, get_prompt_registry


def _write_catalog(
    root: Path,
    *,
    template: str = "Hello ${name}; JSON: {\"ok\": true}",
    variables: str = '["name"]',
) -> None:
    (root / "sample.md").write_text(template, encoding="utf-8")
    (root / "manifest.toml").write_text(
        "\n".join(
            [
                '[prompts."sample"]',
                'file = "sample.md"',
                'version = "1.2.3"',
                'role = "user"',
                f"variables = {variables}",
            ]
        ),
        encoding="utf-8",
    )


def test_packaged_catalog_loads_and_has_audit_identity() -> None:
    registry = get_prompt_registry()

    assert len(registry.prompt_ids) == 14
    assert {
        "agent.task_terminal_review",
        "task_runtime.worker_system",
        "task_runtime.task_context",
        "task_runtime.task_report",
    } <= set(registry.prompt_ids)
    assert "agent.stable_contract" in registry.prompt_ids
    assert "task_runtime.evidence_summary" not in registry.prompt_ids
    assert len(registry.catalog_sha256) == 64
    assert all("@" in ref and "#" in ref for ref in registry.audit_refs())


def test_worker_prompt_and_skills_match_control_contract(db_session) -> None:
    from aiive.skills.catalog import SkillService
    from aiive.task_runtime.control_tools import ControlRegistry

    worker = get_prompt_registry().render("task_runtime.worker_system")
    assert worker.audit_ref.startswith("task_runtime.worker_system@4.5.0#")
    assert "task_answer_subagent" in worker.content and "question_sequence" in worker.content
    assert "连续三次" in worker.content and "主动用 task_finish" in worker.content
    finish = next(definition["function"] for definition in ControlRegistry().definitions()
                  if definition["function"]["name"] == "task_finish")
    assert "stop_reason" in finish["parameters"]["properties"]

    skills = SkillService(db_session)
    document = skills.get("document_processing")
    protected = skills.get("protected_source_delivery")
    assert document is not None and document.version == "1.1.0"
    assert protected is not None and protected.version == "1.3.0"
    for text in (worker.content, document.instructions):
        assert all(tool in text for tool in (
            "list_thread_attachments", "read_attachment", "record_attachment_progress",
            "task_search_capabilities", "task_describe_capability", "criterion_id", "task_finish",
        ))
        assert all(retired not in text for retired in (
            "delegate_task.attachment_ids", "task.state.attachment_processing", "预算不足",
        ))
    for text in (worker.content, protected.instructions):
        assert all(marker in text for marker in (
            "真实", "文件系统", "Shell", "Git",
        ))
        assert all(retired not in text for retired in (
            "task_request_workspace", "status=ready", "isolation=git_worktree", "候选工作区",
        ))
    assert "publish_task_pr" in protected.instructions


def test_render_is_strict_and_preserves_json_braces_and_dollar_values(
    tmp_path: Path,
) -> None:
    _write_catalog(tmp_path)
    registry = PromptRegistry(tmp_path)

    rendered = registry.render("sample", name="A $5 {value}")

    assert rendered.content == 'Hello A $5 {value}; JSON: {"ok": true}'
    assert rendered.audit_ref.startswith("sample@1.2.3#")
    with pytest.raises(PromptCatalogError, match="missing=\\['name'\\]"):
        registry.render("sample")
    with pytest.raises(PromptCatalogError, match="extra=\\['unused'\\]"):
        registry.render("sample", name="A", unused="B")


def test_catalog_rejects_manifest_template_variable_drift(tmp_path: Path) -> None:
    _write_catalog(tmp_path, template="Hello ${name} ${undeclared}")

    with pytest.raises(PromptCatalogError, match="占位变量与 manifest 不一致"):
        PromptRegistry(tmp_path)


def test_catalog_rejects_invalid_dollar_placeholder(tmp_path: Path) -> None:
    _write_catalog(tmp_path, template="Cost is $5 for ${name}")

    with pytest.raises(PromptCatalogError, match=r"无效 \$ 占位符"):
        PromptRegistry(tmp_path)
