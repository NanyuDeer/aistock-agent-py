"""体温归档（spec §5.4）：独立文件、缺失写 null、前值取最近交易日。"""

import json

from aistock_agent.common import intraday_snapshot_archive as arch
from aistock_agent.common import thermal_archive
from aistock_agent.domain.rhythm.rhythm_thermal import derive_thermal


def test_persist_and_load_previous(tmp_path):
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    thermal_archive.persist_thermal(tmp_path, "2026-12-01", facts, scope="intraday")
    payload = json.loads(
        (tmp_path / "2026-12-01-intraday.json").read_text(encoding="utf-8")
    )
    assert payload["score"] == 36.3
    assert payload["band"] == "偏冷"
    assert payload["scope"] == "intraday"
    assert payload["parts"] == {"breadth": 27.5, "limit_down": 40.0, "volume_price": 50.0}

    assert (
        thermal_archive.load_previous_score(tmp_path, "2026-12-02", scope="intraday")
        == 36.3
    )


def test_load_previous_score_ignores_same_day_and_returns_none(tmp_path):
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    thermal_archive.persist_thermal(tmp_path, "2026-12-01", facts, scope="intraday")
    # 同日不算「前值」
    assert thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="intraday") is None
    assert thermal_archive.load_previous_score(tmp_path, "2026-11-30", scope="intraday") is None


def test_load_previous_score_skips_null_and_broken_files(tmp_path):
    (tmp_path / "2026-11-27-intraday.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "2026-11-28-intraday.json").write_text(
        json.dumps({"score": None}), encoding="utf-8"
    )
    (tmp_path / "2026-11-29-intraday.json").write_text(
        json.dumps({"score": 42.5}), encoding="utf-8"
    )
    assert (
        thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="intraday")
        == 42.5
    )


def test_load_previous_score_tolerates_non_object_json(tmp_path):
    # 合法 JSON 但不是对象（如 []）应与坏 JSON 同等降级，而不是 AttributeError。
    # 脏文件放在最新位置，确保加载器真的会读到它（否则合法的旧文件会先返回）。
    (tmp_path / "2026-11-29-intraday.json").write_text("[]", encoding="utf-8")
    (tmp_path / "2026-11-28-intraday.json").write_text(
        json.dumps({"score": 42.5}), encoding="utf-8"
    )
    assert (
        thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="intraday")
        == 42.5
    )


def test_load_previous_score_ignores_other_scope(tmp_path):
    """午间的前值不能取到尾盘/收盘的同日样本。

    两个 scope 必须给**不同分数**：若都写同一个值，跨 scope 泄漏只能靠 eod→None 兜底，
    midday 误读 tail 也不会红（两者同分）。
    """
    midday = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    tail = derive_thermal(
        breadth_ratio=0.5, limit_down=5, amount_ratio=1.3, index_pct=0.8
    )
    thermal_archive.persist_thermal(tmp_path, "2026-11-28", midday, scope="midday")
    thermal_archive.persist_thermal(tmp_path, "2026-11-28", tail, scope="tail")
    assert (
        thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="midday")
        == 36.3
    )
    assert (
        thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="tail") == 61.3
    )
    assert thermal_archive.load_previous_score(tmp_path, "2026-12-01", scope="eod") is None


def test_persist_does_not_overwrite_valid_with_null(tmp_path):
    good = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    thermal_archive.persist_thermal(tmp_path, "2026-12-01", good, scope="midday")
    broken = derive_thermal(
        breadth_ratio=None, limit_down=None, amount_ratio=None, index_pct=None
    )
    thermal_archive.persist_thermal(tmp_path, "2026-12-01", broken, scope="midday")
    payload = json.loads(
        (tmp_path / "2026-12-01-midday.json").read_text(encoding="utf-8")
    )
    assert payload["score"] == 36.3


def _write_intraday(base, date_str, amount):
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{date_str}-1225.json").write_text(
        json.dumps({"raw": {"breadth": {"total_amount_yuan": amount}}}),
        encoding="utf-8",
    )


def test_same_slot_amount_avg_requires_five_days(tmp_path, monkeypatch):
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    for i, day in enumerate(
        ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"]
    ):
        _write_intraday(tmp_path, day, 100.0 + i)
    assert arch.load_same_slot_amount_avg("2026-12-01") is None

    _write_intraday(tmp_path, "2026-11-28", 104.0)
    assert arch.load_same_slot_amount_avg("2026-12-01") == 102.0


def test_same_slot_amount_avg_excludes_same_day(tmp_path, monkeypatch):
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    for i, day in enumerate(
        ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"]
    ):
        _write_intraday(tmp_path, day, 100.0 + i)
    # 当日文件必须被排除：否则会用自己的值污染自己的分母
    assert arch.load_same_slot_amount_avg("2026-11-28") is None


def test_same_slot_amount_avg_ignores_missing_amount(tmp_path, monkeypatch):
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    for i, day in enumerate(
        ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"]
    ):
        _write_intraday(tmp_path, day, 100.0 + i)
    (tmp_path / "2026-11-26-1225.json").write_text(
        json.dumps({"raw": {"breadth": {"total_amount_yuan": None}}}),
        encoding="utf-8",
    )
    assert arch.load_same_slot_amount_avg("2026-12-01") is None


def test_same_slot_amount_avg_takes_most_recent_days(tmp_path, monkeypatch):
    # 6 天、金额互异：必须取最近 5 天（110..150 → 130），而非最旧 5 天（100..140 → 120）
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    for i, day in enumerate(
        [
            "2026-11-23",
            "2026-11-24",
            "2026-11-25",
            "2026-11-26",
            "2026-11-27",
            "2026-11-28",
        ]
    ):
        _write_intraday(tmp_path, day, 100.0 + i * 10)
    assert arch.load_same_slot_amount_avg("2026-12-01") == 130.0


def test_same_slot_amount_avg_tolerates_non_object_json(tmp_path, monkeypatch):
    # 合法 JSON 但不是对象（如 []）应与坏 JSON 同等降级，而不是 AttributeError
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    for i, day in enumerate(
        ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"]
    ):
        _write_intraday(tmp_path, day, 100.0 + i)
    (tmp_path / "2026-11-29-1225.json").write_text("[]", encoding="utf-8")
    assert arch.load_same_slot_amount_avg("2026-12-01") == 102.0


def test_same_slot_amount_avg_rejects_non_positive_days(tmp_path, monkeypatch):
    monkeypatch.setattr(arch, "archive_dir", tmp_path)
    _write_intraday(tmp_path, "2026-11-28", 100.0)
    # 空窗口是「无样本」的合法表达，不能落进 sum/len 的除零
    assert arch.load_same_slot_amount_avg("2026-12-01", days=0) is None
    assert arch.load_same_slot_amount_avg("2026-12-01", days=-1) is None
