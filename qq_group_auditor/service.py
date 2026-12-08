from __future__ import annotations

import logging
from typing import Any, Callable, Protocol

from .models import ActionResult, JoinRequest, ReviewDecision
from .reviewer import LLMReviewError
from .pacing import ActionDeferred
from .config import DEFAULT_BLACKLIST_REJECT_REASON


class ReviewerPort(Protocol):
    async def review(self, *, group_config: dict[str, Any], request: JoinRequest) -> ReviewDecision:
        ...


class PlatformPort(Protocol):
    async def set_group_request(self, request: JoinRequest, *, approve: bool, reason: str) -> None:
        ...


class NotifierPort(Protocol):
    async def notify(
        self,
        *,
        group_config: dict[str, Any],
        request: JoinRequest,
        title: str,
        action: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        ...


class LoggerPort(Protocol):
    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        ...


class AuditService:
    def __init__(
        self,
        reviewer: ReviewerPort,
        platform: PlatformPort,
        notifier: NotifierPort,
        logger: LoggerPort | None = None,
        check_request: Callable[[], None] | None = None,
        blacklist_reason: Callable[[], str] | None = None,
    ) -> None:
        self.reviewer = reviewer
        self.platform = platform
        self.notifier = notifier
        self.logger = logger or logging.getLogger(__name__)
        self.check_request = check_request or (lambda: None)
        self.blacklist_reason = blacklist_reason

    def _blacklist_reason(self, group_config, request) -> str:
        if self.blacklist_reason is not None:
            return self.blacklist_reason()
        return "账号在手工黑名单中" if request.applicant_qq in group_config.get("blacklist_qq_ids", []) else ""

    async def handle_request(
        self,
        group_config: dict[str, Any],
        request: JoinRequest,
    ) -> ActionResult:
        try:
            self.check_request()
            return await self._handle_request(group_config, request)
        except ActionDeferred as exc:
            return ActionResult(action="deferred", reason=str(exc))

    async def _handle_request(
        self, group_config: dict[str, Any], request: JoinRequest,
    ) -> ActionResult:
        reason = self._blacklist_reason(group_config, request)
        if reason:
            return await self._handle_blacklisted_request(group_config, request, reason)
        if request.request_kind == "invite":
            return await self._handle_invited_request(group_config, request)

        try:
            decision = await self._decision_for_request(group_config, request)
        except LLMReviewError as exc:
            self.check_request()
            await self._notify_safely(
                group_config=group_config,
                request=request,
                title="LLM审核异常",
                action="error",
                error=str(exc),
            )
            return ActionResult(
                action="error",
                reason=str(exc),
                review_action="error",
            )

        self.check_request()
        reason = self._blacklist_reason(group_config, request)
        if reason:
            return await self._handle_blacklisted_request(group_config, request, reason)
        if decision.approve:
            try:
                await self.platform.set_group_request(request, approve=True, reason="")
            except ActionDeferred as exc:
                return ActionResult(action="deferred", reason=str(exc))
            except Exception as exc:
                await self._notify_platform_error(group_config, request, "approve", exc)
                return ActionResult(
                    action="error",
                    reason=str(exc),
                    review_action="approve",
                    platform_action="approve",
                    platform_status="failed",
                )
            if group_config.get("notify_on_approve", False):
                await self._notify_safely(
                    group_config=group_config,
                    request=request,
                    title="加群审核通过",
                    action="approve",
                    reason=decision.reason,
                )
            return ActionResult(
                action="approve",
                reason=decision.reason,
                review_action="approve",
                platform_action="approve",
                platform_status="succeeded",
            )

        if decision.reject or group_config.get("failure_action") == "reject":
            reject_reason = str(group_config.get("reject_reason") or "")
            try:
                await self.platform.set_group_request(
                    request,
                    approve=False,
                    reason=reject_reason,
                )
            except ActionDeferred as exc:
                return ActionResult(action="deferred", reason=str(exc))
            except Exception as exc:
                await self._notify_platform_error(group_config, request, "reject", exc)
                return ActionResult(
                    action="error",
                    reason=str(exc),
                    review_action="reject",
                    platform_action="reject",
                    platform_status="failed",
                )
            if group_config.get("notify_on_reject", False):
                await self._notify_safely(
                    group_config=group_config,
                    request=request,
                    title="加群审核拒绝",
                    action="reject",
                    reason=decision.reason,
                )
            return ActionResult(
                action="reject",
                reason=decision.reason,
                review_action="reject",
                platform_action="reject",
                platform_status="succeeded",
            )

        if group_config.get("notify_on_ignore", False):
            await self._notify_safely(
                group_config=group_config,
                request=request,
                title="加群审核忽略",
                action="ignore",
                reason=decision.reason,
            )
        return ActionResult(
            action="ignore",
            reason=decision.reason,
            review_action="ignore",
        )

    async def _handle_blacklisted_request(self, group_config, request, reason) -> ActionResult:
        self.check_request()
        action = "reject" if group_config.get("blacklist_action") == "reject" else "ignore"
        if action == "reject":
            try:
                await self.platform.set_group_request(
                    request, approve=False,
                    reason=group_config.get("blacklist_reject_reason") or DEFAULT_BLACKLIST_REJECT_REASON,
                )
            except ActionDeferred:
                raise
            except Exception as exc:
                await self._notify_platform_error(group_config, request, "reject", exc)
                return ActionResult(action="error", reason=f"{reason}；{exc}", review_action="reject",
                                    platform_action="reject", platform_status="failed")
        if group_config.get(f"notify_on_{action}", False):
            await self._notify_safely(
                group_config=group_config, request=request, title="加群黑名单处理",
                action=action, reason=reason,
            )
        return ActionResult(action=action, reason=reason, review_action=action,
                            platform_action="reject" if action == "reject" else "",
                            platform_status="succeeded" if action == "reject" else "none")

    async def _handle_invited_request(
        self,
        group_config: dict[str, Any],
        request: JoinRequest,
    ) -> ActionResult:
        action = str(group_config.get("invite_action") or "ignore")
        reason = {
            "approve": "受邀入群策略配置为直接通过",
            "reject": "受邀入群策略配置为拒绝",
            "ignore": "受邀入群策略配置为忽略",
        }.get(action, "受邀入群策略无效，已按忽略处理")
        if action == "approve":
            try:
                await self.platform.set_group_request(request, approve=True, reason="")
            except ActionDeferred as exc:
                return ActionResult(action="deferred", reason=str(exc))
            except Exception as exc:
                await self._notify_platform_error(group_config, request, "approve", exc)
                return ActionResult(
                    action="error",
                    reason=str(exc),
                    review_action="approve",
                    platform_action="approve",
                    platform_status="failed",
                )
            if group_config.get("notify_on_approve", False):
                await self._notify_safely(
                    group_config=group_config,
                    request=request,
                    title="受邀入群直接通过",
                    action="approve",
                    reason=reason,
                )
            return ActionResult(
                action="approve",
                reason=reason,
                review_action="approve",
                platform_action="approve",
                platform_status="succeeded",
            )

        if action == "reject":
            try:
                await self.platform.set_group_request(
                    request,
                    approve=False,
                    reason=str(group_config.get("reject_reason") or ""),
                )
            except ActionDeferred as exc:
                return ActionResult(action="deferred", reason=str(exc))
            except Exception as exc:
                await self._notify_platform_error(group_config, request, "reject", exc)
                return ActionResult(
                    action="error",
                    reason=str(exc),
                    review_action="reject",
                    platform_action="reject",
                    platform_status="failed",
                )
            if group_config.get("notify_on_reject", False):
                await self._notify_safely(
                    group_config=group_config,
                    request=request,
                    title="受邀入群已拒绝",
                    action="reject",
                    reason=reason,
                )
            return ActionResult(
                action="reject",
                reason=reason,
                review_action="reject",
                platform_action="reject",
                platform_status="succeeded",
            )

        if group_config.get("notify_on_ignore", False):
            await self._notify_safely(
                group_config=group_config,
                request=request,
                title="受邀入群已忽略",
                action="ignore",
                reason=reason,
            )
        return ActionResult(
            action="ignore",
            reason=reason,
            review_action="ignore",
        )

    async def _decision_for_request(
        self,
        group_config: dict[str, Any],
        request: JoinRequest,
    ) -> ReviewDecision:
        if not request.answer.strip():
            return ReviewDecision(False, "申请答案为空")
        return await self.reviewer.review(group_config=group_config, request=request)

    async def _notify_platform_error(
        self,
        group_config: dict[str, Any],
        request: JoinRequest,
        action: str,
        exc: Exception,
    ) -> None:
        await self._notify_safely(
            group_config=group_config,
            request=request,
            title="平台审核接口异常",
            action=action,
            error=str(exc),
        )

    async def _notify_safely(
        self,
        *,
        group_config: dict[str, Any],
        request: JoinRequest,
        title: str,
        action: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        try:
            await self.notifier.notify(
                group_config=group_config,
                request=request,
                title=title,
                action=action,
                reason=reason,
                error=error,
            )
        except ActionDeferred:
            raise
        except Exception:
            self.logger.warning("failed to send audit notification", exc_info=True)
