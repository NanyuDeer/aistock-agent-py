"""RunArchive 落盘测试（P1-3a）。

覆盖：
- 按 <base_dir>/<report_date>/<profile>/<run_id>.json 落盘并创建父目录
- JSON 内容保真、ensure_ascii=False、indent=2
- run_id 文件名清洗（非 alnum/-_. 替换为 _）
"""

import json
from pathlib import Path

import pytest

from aistock_agent.common.run_archive import write_run_archive


def test_writes_json_under_report_date_and_profile(tmp_path: Path) -> None:
    """落盘路径 = base_dir/report_date/profile/run_id.json，并自动创建父目录。"""
    payload: dict[str, object] = {"run_id": "morning:2026-11-28", "ok": True}

    path = write_run_archive(
        profile="morning",
        run_id="run-1",
        report_date="2026-11-28",
        payload=payload,
        base_dir=tmp_path,
    )

    expected = tmp_path / "2026-11-28" / "morning" / "run-1.json"
    assert path == expected
    assert path.exists()
    assert path.parent.is_dir()


def test_json_content_round_trips_with_unicode_and_indent(tmp_path: Path) -> None:
    """JSON 用 ensure_ascii=False 与 indent=2，中文可读且内容保真。"""
    payload: dict[str, object] = {
        "baseline": {"variant": "legacy_morning", "output": {"summary": "隔夜走弱"}},
        "count": 2,
    }

    path = write_run_archive(
        profile="morning",
        run_id="run-2",
        report_date="2026-11-28",
        payload=payload,
        base_dir=tmp_path,
    )

    text = path.read_text(encoding="utf-8")
    assert "隔夜走弱" in text
    assert "\n  " in text
    assert json.loads(text) == payload


@pytest.mark.parametrize(
    ("run_id", "expected_name"),
    [
        ("morning:2026-11-28", "morning_2026-11-28.json"),
        ("a/b c*d", "a_b_c_d.json"),
        ("ok-name_1.2", "ok-name_1.2.json"),
    ],
)
def test_sanitizes_run_id_for_filename(
    tmp_path: Path, run_id: str, expected_name: str
) -> None:
    """文件名中的非 alnum/-_. 字符统一替换为 _。"""
    path = write_run_archive(
        profile="morning",
        run_id=run_id,
        report_date="2026-11-28",
        payload={},
        base_dir=tmp_path,
    )

    assert path.name == expected_name
