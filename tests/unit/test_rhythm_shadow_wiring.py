"""影子接线（spec §2 非目标）：体温/F 落库与上卡，但 position_index 必须不变。"""

import inspect

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.domain.rhythm import rhythm_engine as engine
from aistock_agent.domain.rhythm import rhythm_force, rhythm_thermal
from aistock_agent.tools.data.data_client import NodeApiClient
from aistock_agent.utils.paths import project_root

SRC = "src/aistock_agent/agents/workers/rhythm_master.py"


def test_shadow_fields_do_not_change_position_index():
    """derive_position_index 的入参里不允许出现体温/外力，档位与影子字段无关。"""
    # 刻意避开档位天花板：横盘 → 非多头非破位 base=2，established+strong 主线 +1 → 3。
    # 若用连涨序列（base=3）会得 4 = LADDER_MAX，任何上漂都被 clamp 吃掉，变异抓不到。
    closes = [3400.0 + (i % 2) for i in range(70)]
    mainline = {"state": "established", "strength": "strong", "breakdown": False}
    idx, _ = engine.derive_position_index(
        index_closes=closes, mainline=mainline, event_d=None, event_result=None
    )
    assert "thermal" not in engine.derive_position_index.__code__.co_varnames
    assert "force" not in engine.derive_position_index.__code__.co_varnames
    assert idx == 3


def test_card_carries_market_thermal_and_force_without_wiring():
    """卡里两个字段必须存在、**各自**带 wired_to_position=False。"""
    text = (project_root() / SRC).read_text(
        encoding="utf-8"
    )
    assert '"market_thermal"' in text
    # 两处都要有：只断言「出现过一次」时，删掉 force 那处照样绿
    assert text.count('"wired_to_position": False') >= 2


def test_thermal_scope_is_shared_between_write_and_previous_read():
    """落库与读前值必须同一 scope：分叉会让 ΔT 恒为 0（同日）或跨口径（午间 vs 尾盘）。"""
    text = (project_root() / SRC).read_text(
        encoding="utf-8"
    )
    assert text.count("scope=slot") >= 2



def test_string_typed_breadth_degrades_instead_of_raising():
    """Node 吐字符串时体温降级为 None（missing 点名该项），不准让 str 进算术拖垮整卡。

    `cast` 只会骗过 mypy：字符串会一路进到 derive_thermal 的比较与乘加里抛 TypeError，
    整张 midday 卡降级成兜底文案——比「体温缺失」严重得多。
    """
    facts = wm._derive_thermal_from_breadth(
        {"advance_ratio": "0.275", "limit_down_count": 18},
        amount_ratio=1.0,
        index_pct=-0.5,
    )
    assert facts.score is None
    assert facts.band is None
    assert "breadth_ratio" in facts.missing

    # 跌停项同理：字符串 → 缺失，不是 0（0 家跌停会被当成 90 分的极端偏热）
    facts = wm._derive_thermal_from_breadth(
        {"advance_ratio": 0.275, "limit_down_count": "18"},
        amount_ratio=1.0,
        index_pct=-0.5,
    )
    assert facts.score is None
    assert "limit_down" in facts.missing

    # 正常数值仍照常出分（守卫不是把整条链路关掉）
    ok = wm._derive_thermal_from_breadth(
        {"advance_ratio": 0.275, "limit_down_count": 18},
        amount_ratio=1.0,
        index_pct=-0.5,
    )
    assert ok.score == 36.3 and ok.band == "偏冷"
    # 版本号必须跟着体温自己那张阈值表走：传 settings 的盘中版本会让两条轴共用一个号，
    # 影子期分不出「体温阈值变」和「盘中阈值变」
    assert ok.threshold_version == rhythm_thermal.THRESHOLD_VERSION
    assert wm._num_or_none(True) is None  # bool 不是数
    assert wm._num_or_none(None) is None
    assert wm._num_or_none("123") is None


HISTORY_YI = [
    -38.0, -490.0, 8.0, 1077.0, 482.0, -83.0, -200.0, 150.0, -320.0, 60.0,
    -410.0, 90.0, -150.0, 220.0, -70.0, -260.0, 310.0, -120.0, 40.0, -90.0,
]


def test_main_force_evidence_is_in_yi_not_yuan():
    """行为级守单位：z 对量纲不变，漏了 /1e8 时 F 一分不差，只有 evidence 会错 1e8 倍。

    文本断言（`"/ 1e8" in text`）靠不住——本文件别处（`_snapshot_amount`）也有 `/ 1e8`，
    删掉这里的那道除法也不会变红。所以必须对落库的数值本身做量级断言。
    """
    facts = wm._derive_force_from_payload(
        {"net_yuan": -557.0 * 1e8, "history_yuan": [v * 1e8 for v in HISTORY_YI]},
        thermal_now=36.3,
        thermal_prev=None,
        thermal_band="偏冷",
    )
    net_yi = facts.evidence["main_force_net_yi"]
    assert net_yi == -557.0
    # 两市主力净额历史极值约 ±2000 亿；到 1e5 说明存的是「元」（1e10 量级）
    assert abs(net_yi) < 1e5
    # z 必须是按 HISTORY_YI 独立手算的值（mean=10.3、sd≈335.18 → (-557-10.3)/335.18）：
    # 当日与 history 只要有一道除法漏了，z 就偏离，且 score 会从 -1 变成 0。
    assert abs(facts.z - (-1.6925)) < 1e-3
    assert facts.score == -1
    assert facts.attribution == "全面撤退"
    # 外力同样记自己那张阈值表的版本（不借用盘中的 v1-20261104）
    assert facts.threshold_version == rhythm_force.THRESHOLD_VERSION

    # 元/亿两套输入得到同一个 z —— 这条只是**演示** z 对量纲不变，不能当守卫：
    # 只漏 history 那道除法时，两边都会塌缩成 -mean/sd 而恰好仍然相等。真正守门的是
    # 上面钉死的 z/score/attribution。
    same = wm._derive_force_from_payload(
        {"net_yuan": -557.0, "history_yuan": HISTORY_YI},
        thermal_now=36.3,
        thermal_prev=None,
        thermal_band="偏冷",
    )
    assert same.z == facts.z and same.score == facts.score

    # history 不足 20 日：透传短序列 → 显式缺失，不补零、不凑数
    short = wm._derive_force_from_payload(
        {"net_yuan": -557.0 * 1e8, "history_yuan": [v * 1e8 for v in HISTORY_YI[:19]]},
        thermal_now=36.3,
        thermal_prev=None,
        thermal_band="偏冷",
    )
    assert short.score is None
    assert "main_force_history" in short.missing

    # main_force 整块缺失（fflow 取不到 / 旧归档没有该块）→ 缺失留痕，不伪造 0
    empty = wm._derive_force_from_payload(
        {},
        thermal_now=None,
        thermal_prev=None,
        thermal_band=None,
    )
    assert empty.score is None and "main_force" in empty.missing


def test_force_source_always_requests_breadth():
    """外力与体温同源：关掉宽度 → 体温缺失 → F **恒 ≤0**（正向要体温验证），
    影子期会静默统计成「外力从来没正过」，没有任何报错，只有一行 missing=['thermal']。

    所以取外力那次请求必须保留宽度，且客户端的缺省值不能被改成 False。
    """
    params = inspect.signature(NodeApiClient.get_intraday_sectors).parameters
    assert params["include_breadth"].default is True

    for rel in (
        "src/aistock_agent/agents/workers/rhythm_master.py",
        "src/aistock_agent/common/intraday_snapshot_archive.py",
    ):
        # 去掉空白再比，防止 `include_breadth = False` 这种写法绕过
        text = (project_root() / rel).read_text(encoding="utf-8").replace(" ", "")
        assert "include_breadth=False" not in text, f"{rel} 关掉了宽度，外力会恒偏空"


def test_run_passes_limit_down_into_card_builder():
    """`run()` 必须把跌停家数传给 `_build_rhythm_card`，否则卡面 note 静默变 null。

    `test_rhythm_intraday` 的 note 用例走的是测试自己的装配路径（把 extra 直接喂给
    `_build_rhythm_card`），**覆盖不到 `run()` 的调用面**。实测：把 `run()` 里的
    `thermal_limit_down=` 删掉，172 个用例全绿，而卡面 note 变成 None——分档还在、
    零报错，组会打开卡片只会看到一片空白。
    这里用源码计数兜一层（与 `wired_to_position` 同款取舍：抓遗漏，不抓拼写变体）。
    """
    text = (project_root() / SRC).read_text(encoding="utf-8")
    assert text.count("thermal_limit_down=") >= 1
