"""本地改码闭环的邮件通知接口（占位，尚未接 SMTP）。

本地 Trae 在独立分支 push 后调用 ``notify_local_changes`` 通知用户；
服务器 A 链路不使用本模块，也不得在此自动发信。

用户后续接入时：复用 ``common/mail_sender``（或外部 qq-mail-send），
配置好 SMTP 后把本函数替换为真实实现即可；字段口径见
``docs/superpowers/specs/2026-12-10-iterate-manual-trigger-and-local-loop-design.md`` §5.3。
"""

from typing import Literal, TypedDict


class LocalChangeNotification(TypedDict):
    """本地改码通知载荷（邮件必含：分支/commit/改动文件/测试结果/待确认）。"""

    report_date: str
    branch: str
    base_branch: str
    commit: str
    changed_files: list[str]
    diff_stat: str
    test_commands: list[str]
    test_results: str
    cloud_test_result: str | None
    report_summary: str
    status: Literal["awaiting_approval", "tests_failed"]


def notify_local_changes(payload: LocalChangeNotification) -> None:
    """发送改码完成通知（占位）。

    明确失败而不是静默成功：避免未接 SMTP 时被误认为邮件已发出。
    """
    raise NotImplementedError(
        "notify_local_changes 尚未接入邮件发送；请配置 SMTP 后实现本占位函数"
    )
