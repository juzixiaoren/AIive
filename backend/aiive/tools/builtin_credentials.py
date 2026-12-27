"""服务器侧 HTTPS 凭据管理工具（供 http_request 的 credential 名称使用）。"""
from typing import Any, override

from aiive.tools.base import BaseTool


class ManageHttpCredentialTool(BaseTool):
    @override
    def _run(
        self,
        action: str,
        name: str = "",
        host: str = "",
        authorization: str = "",
    ) -> dict[str, Any]:
        from aiive.web.credentials import (
            CredentialStoreError,
            add_credential,
            delete_credential,
            list_credentials,
            resolve_secret_reference,
            update_credential,
        )

        normalized = action.strip().lower()
        try:
            if normalized == "list":
                return {"ok": True, "credentials": list_credentials()}
            if normalized == "add":
                secret = resolve_secret_reference(authorization)
                return {"ok": True, "credential": add_credential(name, host, secret)}
            if normalized == "update":
                secret = resolve_secret_reference(authorization)
                return {"ok": True, "credential": update_credential(name, host, secret)}
            if normalized == "delete":
                return {"ok": True, "credential": delete_credential(name)}
            raise CredentialStoreError("invalid_credential_action")
        except CredentialStoreError as error:
            code = str(error)
            if code == "credential_store_unavailable":
                return {
                    "ok": False,
                    "error_type": "http_credential_error",
                    "error": code,
                    "outcome_known": False,
                    "side_effect_started": True,
                    "retryable": True,
                    "instruction": "凭据存储写入结果未知，先调用 list 核对凭据状态再决定是否重试。",
                }
            return {
                "ok": False,
                "error_type": "http_credential_error",
                "error": code,
                "outcome_known": True,
                "side_effect_started": False,
                "retryable": code in {
                    "invalid_credential_action",
                    "invalid_credential_name",
                    "invalid_credential_host",
                    "invalid_credential_authorization",
                    "credential_secret_reference_expired",
                },
            }
