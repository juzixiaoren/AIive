"""Domain tool handlers (implementation) split from builtin_tools."""

import json
from typing import override

from aiive.tools.base import BaseTool
from aiive.tools.page_limits import WEB_PAGE_CHARS

class WebSearchTool(BaseTool):
    @override
    def _run(self, query: str, limit: int = 5):
        from aiive.web import search_web

        return search_web(query, limit=limit)


class FetchWebPageTool(BaseTool):
    @override
    def _run(
        self, url: str, max_chars: int = WEB_PAGE_CHARS, offset: int = 0,
        expected_content_hash: str | None = None,
    ):
        from aiive.config import settings
        from aiive.runtime.token_counter import LiteLLMTokenCounter
        from aiive.web import fetch_web_page

        page = fetch_web_page(url, offset=offset, max_chars=max_chars, expected_content_hash=expected_content_hash)
        body = page["text"]
        # Reserve room for the execution receipt and message metadata. Measure the
        # serialized page, since quoted/control characters can expand on the wire.
        while body and LiteLLMTokenCounter.count_text(
            json.dumps({"ok": True, "result": json.dumps(page, ensure_ascii=False)}, ensure_ascii=False),
            model=settings.aiive_llm_model,
        ) > settings.aiive_tool_result_inline_tokens:
            if len(body) == 1:
                raise ValueError("web_page_metadata_exceeds_tool_budget")
            body = body[:max(1, len(body) // 2)]
            page.update(text=body, next_offset=offset + len(body), truncated=True)
        return page


class HttpRequestTool(BaseTool):
    @override
    def _run(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        credential: str = "",
        json_body: dict[str, object] | None = None,
        timeout_seconds: int = 15,
    ):
        from aiive.web.client import WebAccessError, http_request

        try:
            return http_request(
                method,
                url,
                headers=headers,
                credential=credential,
                json_body=json_body,
                timeout_seconds=timeout_seconds,
            )
        except WebAccessError as error:
            code = str(error)
            preflight_blocked = (
                code.startswith("forbidden_request_header:")
                or code in {
                    "credential_unavailable", "credential_origin_mismatch",
                    "unsupported_http_method", "invalid_headers", "invalid_json_body",
                    "invalid_timeout", "invalid_url", "only_public_http_https_urls_allowed",
                    "non_standard_port_blocked", "private_host_blocked", "host_resolution_failed",
                    "private_or_reserved_address_blocked",
                }
            )
            if not preflight_blocked:
                raise
            return {
                "ok": False,
                "error_type": "http_request_blocked",
                "error": code,
                "outcome_known": True,
                "side_effect_started": False,
            }
