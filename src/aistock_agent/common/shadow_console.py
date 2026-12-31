"""影子对比评测台生成器：扫描 RunArchive 目录，生成单文件自包含 HTML。

与 ``render_review_shadow.py``（review 单点渲染）不同，本模块把**所有**
profile 的影子对比（review / morning / 后续接入的 agent）聚合到**同一个**
``统一报告对比评测台.html``，按 ``content_type`` 分派渲染。

设计约束：
- 只读文件系统、只写一个 HTML，不 import 业务包（避免 common → research 反向依赖）；
- 宽松解析：旧归档缺少新字段也能渲染，采不到的量显示「—」；
- 幂等：同一输入重复生成，页面内容一致（除生成时间戳）；
- 由 ``common/run_archive.write_run_archive`` 写成功后延迟 import 调用本模块，
  实现「落库即自动刷新」，失败只告警、不阻断归档主链路。
"""

from __future__ import annotations

import html
import json
from collections.abc import Sequence
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from aistock_agent.common.m4_eval import (
    compute_m4_stats,
    env_flag_enabled,
    resolve_m4_archive_root,
    resolve_m4_formal_roots,
    scan_formal_packages,
    scan_m4_manifests,
    scoring_state,
    select_formal_packages_per_day,
)
from aistock_agent.common.markdown_lite import render_markdown
from aistock_agent.utils.paths import project_root

# 世界模型相关条目（锁分前共享页一律不展示，含旧归档匿名标记）
_WORLD_FEATURES = frozenset({"world_market_insight", "world_rhythm_morning"})
_STRICT_PIT_LABEL = "样本口径：严格 PIT。"
_RECONSTRUCTED_LABEL = "样本口径：事后重建。"
_STRICT_PIT_CUTOFF = time(16, 0)
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 默认归档根（相对仓库根）
DEFAULT_RUNS_DIR = Path("docs/agent-outputs/runs")
# 输出文件名
CONSOLE_FILENAME = "统一报告对比评测台.html"

# content_type → 左侧栏标题
CONTENT_LABEL = {
    "briefing_v1": "简报信封",
    "markdown": "溯源正文",
    "dual_layer": "双层（文字+音频）",
    "json": "结构化内容",
}

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>统一报告对比评测台 · aistock</title>
<style>
:root{--bg:#f5f7fb;--card:#fff;--ink:#1f2937;--muted:#6b7280;--line:#e5e7eb;
--brand:#4d7cfe;--ok:#16a34a;--bad:#dc2626;--warn:#d97706;--neutral:#64748b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.notice{position:sticky;top:0;z-index:10;padding:9px 20px;background:#fff3cd;border-bottom:1px solid #f0d58c;color:#7a4b00;font-weight:700;font-size:13px}
header{padding:16px 20px 12px;background:var(--card);border-bottom:1px solid var(--line)}
header h1{margin:0 0 4px;font-size:20px}
header .sub{color:var(--muted);font-size:13px}
.toolbar{position:sticky;top:36px;z-index:9;display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:8px 20px;background:rgba(245,247,251,.96);border-bottom:1px solid var(--line)}
.toolbar input{flex:0 0 220px;padding:6px 10px;border:1px solid var(--line);border-radius:8px;font-size:14px;outline:none}
.toolbar select{padding:6px 8px;border:1px solid var(--line);border-radius:8px;font-size:13px}
.wrap{max-width:1180px;margin:0 auto;padding:16px 20px 60px}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:16px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 14px}
.stat .k{font-size:11px;color:var(--muted)}
.stat .v{font-size:20px;font-weight:700}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:16px;overflow:hidden}
.card-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:12px 16px;border-bottom:1px solid var(--line);cursor:pointer}
.card-head .name{font-weight:700}
.card-head .meta{color:var(--muted);font-size:12.5px}
.badge{font-size:11px;font-weight:600;padding:1px 9px;border-radius:999px;white-space:nowrap}
.b-valid{background:#e9f9ef;color:var(--ok)}.b-invalid{background:#fdeaea;color:var(--bad)}
.b-insufficient{background:#f1f5f9;color:var(--neutral)}.b-unknown{background:#fdf3e4;color:var(--warn)}
.b-pre{background:#eef3ff;color:var(--brand)}.b-mid{background:#e6f7fd;color:#0ea5e9}.b-post{background:#fdf3e4;color:var(--warn)}
.b-strict{background:#e9f9ef;color:var(--ok)}.b-recon{background:#fdf3e4;color:var(--warn)}.b-synth{background:#eef2ff;color:#4f46e5}
.m4-table{width:100%;border-collapse:collapse;font-size:12.5px}
.m4-table th,.m4-table td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top;word-break:break-all}
.m4-table th{background:#f3f4f6}
.m4-section{margin-bottom:16px}
.m4-section h2{font-size:15px;margin:0 0 8px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:1px;background:var(--line)}
.col{background:var(--card);padding:14px 16px;min-width:0}
.col h3{font-size:12px;margin:0 0 8px;text-transform:uppercase;letter-spacing:.4px;color:var(--muted)}
.col .ct{font-size:11px;color:var(--brand);margin-bottom:6px}
.col .status{margin-bottom:8px}
pre{white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.5px;line-height:1.5;color:#374151;background:#fafbfc;border:1px solid var(--line);border-radius:8px;padding:10px 12px;max-height:460px;overflow:auto;margin:0}
.diff{border-top:1px solid var(--line);padding:12px 16px;background:#fcfcfd}
.diff h4{margin:0 0 6px;font-size:12px;color:var(--muted)}
.diff pre{max-height:200px}
.empty{color:var(--muted);font-style:italic;font-size:13px;padding:20px;text-align:center}
.md{font-size:13.5px;line-height:1.65;max-height:460px;overflow:auto;background:#fafbfc;border:1px solid var(--line);border-radius:8px;padding:10px 14px}
.md h3,.md h4,.md h5,.md h6{margin:14px 0 6px;line-height:1.45}
.md h3{font-size:16px;padding-bottom:5px;border-bottom:1px solid var(--line)}
.md h4{font-size:14.5px}.md h5{font-size:13.5px;color:#1f2937}.md h6{font-size:13px;color:#374151}
.md p{margin:7px 0}
.md ul{margin:5px 0 9px;padding-left:22px}.md ul ul{margin:3px 0}
.md li{margin:3px 0}.md li::marker{color:#9ca3af}
.md strong{color:#0f172a}
.md code{padding:1px 5px;background:#f3f4f6;border-radius:4px;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px}
.md pre.code{padding:10px 12px;background:#f3f4f6;border-radius:6px;overflow:auto;margin:8px 0}
.md pre.code code{padding:0;background:none}
.md blockquote{margin:8px 0;padding:4px 12px;border-left:3px solid var(--line);color:var(--muted)}
.md hr{margin:12px 0;border:0;border-top:1px solid var(--line)}
.md table{border-collapse:collapse;width:100%;font-size:12.5px;margin:8px 0}
.md th,.md td{border:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}
.md th{background:#f3f4f6}
.bf-meta{color:var(--muted);font-size:12px;margin:6px 0 0}
@media(max-width:820px){.cols{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="notice">内部评测页 · 左栏旧链仅作对照，不是新链证据或正确答案</div>
<header>
  <h1>统一报告对比评测台</h1>
  <div class="sub">所有出报告 Agent 的旧链 vs 新链单页并排对比 · 由 shadow_console 扫描 RunArchive 自动生成</div>
</header>
<div class="toolbar">
  <input id="q" placeholder="搜索 feature / 日期 / run_id…">
  <select id="sel"><option value="">全部类型</option></select>
</div>
<div class="wrap">
  <div class="stats" id="stats"></div>
  <div class="card m4-section">
    <div class="card-head" style="cursor:default">
      <span class="name">M4 归档（采集 / 准入 / 进度）</span>
      <span class="meta">formal 打包成功结果才计入正式样本；qualified 仅表示可进入正式打包；19:00 归档准入 ≠ 16:00 严格 PIT</span>
    </div>
    <div style="padding:12px 16px" id="m4"></div>
  </div>
  <div id="list"></div>
</div>
<script>
const DATA = /*__DATA__*/[];
const CONTENT_LABEL = /*__LABEL__*/{};
const M4_DATA = /*__M4_DATA__*/[];
const M4_STATS = /*__M4_STATS__*/{};
const FORMAL_DATA = /*__FORMAL_DATA__*/[];
const M4_LOCKED = /*__M4_LOCKED__*/false;

function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function statusBadge(s){if(!s)return '<span class="badge b-unknown">未知</span>';const m={'valid':'b-valid','invalid':'b-invalid','insufficient':'b-insufficient'};return '<span class="badge '+(m[s]||'b-unknown')+'">'+esc(s)+'</span>';}
function slotBadge(s){if(!s)return '';const m={'pre':'b-pre','mid':'b-mid','post':'b-post'};return '<span class="badge '+(m[s]||'')+'">'+esc(s)+'</span>';}
function sampleKindBadge(d){
  const sk = d && d.comparison && d.comparison.sample_kind;
  if(!sk) return '';
  const m = {strict:['严格 PIT','b-strict'], strict_pit:['严格 PIT','b-strict'], reconstructed_post_hoc:['事后重建','b-recon'], synthetic:['构造样本','b-synth']};
  const hit = m[sk];
  if(!hit) return '<span class="badge b-unknown">'+esc(sk)+'</span>';
  return '<span class="badge '+hit[1]+'">'+hit[0]+'</span>';
}
function m4Badge(v){
  if(!v) return '<span class="badge b-unknown">未知</span>';
  const cls = (v==='captured'||v==='qualified') ? 'b-strict' : (v==='failed'||v==='rejected') ? 'b-invalid' : 'b-unknown';
  return '<span class="badge '+cls+'">'+esc(v)+'</span>';
}
function renderM4(){
  const el = document.getElementById('m4');
  if(!el) return;
  let h = '';
  if(M4_LOCKED){
    h += '<div class="meta" style="margin-bottom:8px">锁分前共享页仅展示本批采集、准入与进度；不展示 X/Y 正文、来源提示、内部 claim ID 或样本口径标签。19:00 归档准入仅表示可进入正式评审，不等同于 16:00 严格 PIT（16:00 严格 PIT 需状态行在该截面可读）。</div>';
    if(M4_DATA.length){
      h += '<table class="m4-table"><thead><tr><th>交易日</th><th>采集状态</th><th>准入状态</th><th>读取时刻（19:00 截点）</th></tr></thead><tbody>';
      for(const m of M4_DATA){
        h += '<tr><td>'+esc(m.trade_date||'—')+'</td><td>'+m4Badge(m.capture_status)+'</td><td>'+m4Badge(m.admission_status)+'</td><td>'+esc(m.read_at||'—')+'</td></tr>';
      }
      h += '</tbody></table>';
    } else {
      h += '<div class="empty">尚无 formal 打包成功样本</div>';
    }
    el.innerHTML = h;
    return;
  }
  if(M4_DATA.length){
    h += '<table class="m4-table"><thead><tr>'
      + '<th>交易日</th><th>采集状态</th><th>准入状态</th><th>读取时刻</th>'
      + '<th>state_row_version</th><th>payload_row_version</th>'
      + '<th>state computed_at</th><th>payload computed_at</th>'
      + '<th>SHA-256</th><th>失败 / 拒绝原因</th><th>manifest</th>'
      + '</tr></thead><tbody>';
    for(const m of M4_DATA){
      const sha = m.sha256 || {};
      const shaText = Object.keys(sha).map(k=>esc(k)+': '+esc(sha[k])).join('\\n') || '—';
      const why = [m.failure_reason].concat(m.reasons||[]).filter(Boolean);
      h += '<tr>'
        + '<td>'+esc(m.trade_date||'—')+'</td>'
        + '<td>'+m4Badge(m.capture_status)+'</td>'
        + '<td>'+m4Badge(m.admission_status)+'</td>'
        + '<td>'+esc(m.read_at||'—')+'</td>'
        + '<td>'+esc(m.state_row_version||'—')+'</td>'
        + '<td>'+esc(m.payload_row_version||'—')+'</td>'
        + '<td>'+esc(m.state_computed_at||'—')+'</td>'
        + '<td>'+esc(m.payload_computed_at||'—')+'</td>'
        + '<td><pre style="max-height:120px">'+shaText+'</pre></td>'
        + '<td>'+esc(why.join('；')||'—')+(m.parse_error?'<br>解析错误：'+esc(m.parse_error):'')+'</td>'
        + '<td>'+esc(m.manifest_path||'')+'</td>'
        + '</tr>';
    }
    h += '</tbody></table>';
  } else {
    h += '<div class="empty">尚未扫描到 M4 manifest（检查 --m4-archive-root / AISTOCK_M4_ARCHIVE_ROOT）</div>';
  }
  if(FORMAL_DATA.length){
    h += '<h3 style="font-size:13px;margin:14px 0 6px">formal 打包成功结果</h3><ul>';
    for(const f of FORMAL_DATA){
      h += '<li>'+esc(f.trade_date||'—')+' · '+esc(f.state_row_version||'—')+' · '+esc(f.payload_computed_at||'—')+' · '+esc(f.label||'')+' · '+esc(f.manifest_path||'')+'</li>';
    }
    h += '</ul>';
  }
  el.innerHTML = h;
}
function renderWorldHighlights(d){
  const c = d.comparison;
  if(!c) return '';
  let h = '';
  if(d.feature_id === 'world_rhythm_morning' || c.explanation_ref !== undefined || c.reference_status !== undefined){
    const rs = c.reference_status || {};
    const st = rs.status || (c.explanation_ref ? 'attached' : 'skipped');
    const gaps = Array.isArray(c.gaps) ? c.gaps : [];
    h += '<div class="diff"><h4>解释性引用对照（rhythm morning）</h4>'
      + '<div>引用状态：<span class="badge '+(st==='attached'?'b-strict':'b-recon')+'">'+esc(st)+'</span>'
      + (rs.reason ? ' <span class="meta">原因：'+esc(rs.reason)+'</span>' : '')+'</div>'
      + '<pre style="margin-top:6px">explanation_ref：'+esc(c.explanation_ref ? JSON.stringify(c.explanation_ref, null, 2) : '（无）')+'</pre>'
      + '<pre style="margin-top:6px">缺口：'+esc(gaps.length ? gaps.join('；') : '—')+'</pre>'
      + '</div>';
  }
  if(Array.isArray(c.rows) && c.rows.length){
    h += '<div class="diff"><h4>五问对照（market_insight）</h4><table class="m4-table"><thead><tr>'
      + '<th>问题</th><th>状态</th><th>一致性</th><th>缺失 / 缺口</th></tr></thead><tbody>';
    for(const r of c.rows){
      h += '<tr><td>'+esc(r.question||'')+'</td><td>'+esc(r.shadow_status||'')+'</td>'
        + '<td>'+esc(r.consistency||'')+'</td><td>'+esc((r.shadow_missing||[]).join('；')||'—')+'</td></tr>';
    }
    h += '</tbody></table></div>';
  }
  return h;
}

function renderSide(side){
  const ct = side.content_type || 'json';
  const label = CONTENT_LABEL[ct] || ct;
  let body = '';
  if(side.html){ body = '<div class="md">'+side.html+'</div>'; }
  else if(side.content == null){ body = '<pre>（无内容）</pre>'; }
  else if(typeof side.content === 'string'){ body = '<pre>'+esc(side.content)+'</pre>'; }
  else { body = '<pre>'+esc(JSON.stringify(side.content, null, 2))+'</pre>'; }
  return '<div class="ct">'+esc(label)+' · '+esc(side.variant||'')+'</div>'
    + '<div class="status">'+statusBadge(side.status)+'</div>'
    + body;
}

function renderCard(d){
  return '<div class="card" data-q="'+esc((d.feature_id+' '+d.report_date+' '+d.run_id+' '+d.profile).toLowerCase())+'" data-feature="'+esc(d.feature_id)+'">'
    + '<div class="card-head">'
    +   '<span class="name">'+esc(d.feature_id)+'</span>'
    +   '<span class="meta">'+esc(d.report_date)+'</span>'
    +   slotBadge(d.slot)
    +   sampleKindBadge(d)
    +   '<span class="meta">'+esc(d.profile)+'</span>'
    +   '<span class="meta" style="margin-left:auto">'+esc(d.run_id)+'</span>'
    + '</div>'
    + '<div class="cols">'
    +   '<div class="col"><h3>旧链 Baseline</h3>'+renderSide(d.baseline)+'</div>'
    +   '<div class="col"><h3>新链 Candidate</h3>'+renderSide(d.candidate)+'</div>'
    + '</div>'
    + renderWorldHighlights(d)
    + '<div class="diff"><h4>指标 / 差异</h4><pre>'+esc(JSON.stringify({token:d.token,timings:d.timings,evidence_count:d.evidence_count,comparison:d.comparison}, null, 2))+'</pre></div>'
    + '</div>';
}

function render(){
  const q = document.getElementById('q').value.trim().toLowerCase();
  const feat = document.getElementById('sel').value;
  const list = DATA.filter(d => {
    const mq = !q || (d.feature_id+' '+d.report_date+' '+d.run_id+' '+d.profile).toLowerCase().includes(q);
    const mf = !feat || d.feature_id === feat;
    return mq && mf;
  });
  if(M4_LOCKED){
    document.getElementById('stats').innerHTML =
      '<div class="stat"><div class="k">正式样本数（独立交易日）</div><div class="v">'+(M4_STATS.formal_count||0)+'</div></div>'
      +'<div class="stat"><div class="k">锁分状态</div><div class="v" style="font-size:14px">锁分前</div></div>'
      +'<div class="stat"><div class="k">口径区分</div><div class="v" style="font-size:14px">19:00 归档准入 ≠ 16:00 严格 PIT</div></div>';
  } else {
  document.getElementById('stats').innerHTML =
    '<div class="stat"><div class="k">可准入样本数</div><div class="v">'+(M4_STATS.admissible_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">正式样本数（独立交易日）</div><div class="v">'+(M4_STATS.formal_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">M4 归档记录</div><div class="v">'+(M4_STATS.manifest_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">对比总数</div><div class="v">'+DATA.length+'</div></div>'
    +'<div class="stat"><div class="k">当前显示</div><div class="v">'+list.length+'</div></div>'
    +'<div class="stat"><div class="k">feature 数</div><div class="v">'+new Set(DATA.map(d=>d.feature_id)).size+'</div></div>';
  }
  document.getElementById('list').innerHTML = list.length ? list.map(renderCard).join('') : '<div class="empty">无匹配（可能 runs 目录尚无归档）</div>';
}

document.getElementById('q').addEventListener('input', render);
const feats = [...new Set(DATA.map(d=>d.feature_id))].sort();
document.getElementById('sel').innerHTML = '<option value="">全部类型</option>' + feats.map(f=>'<option value="'+esc(f)+'">'+esc(f)+'</option>').join('');
document.getElementById('sel').addEventListener('change', render);
renderM4();
render();
</script>
</body>
</html>"""


def _esc(value: object) -> str:
    """HTML 转义（含引号）。"""
    return html.escape(str(value), quote=True)


def _text_items(value: object) -> list[str]:
    """列表 → 非空字符串列表；非列表按空处理。"""
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _render_briefing(content: dict[str, object]) -> str | None:
    """把 briefing 契约信封 / 旧晨报 output 渲染成可读 HTML；无法识别返回 None。

    旧晨报（legacy_morning）的真实报告在 ``display_report.details`` markdown；
    契约信封（morning_contract_v1）的结构在 headline/body。两者都直接展示关键
    字段，避免评测台只看到一大坨 JSON。
    """
    blocks: list[str] = []

    display = content.get("display_report")
    if isinstance(display, dict):
        summary = display.get("summary")
        details = display.get("details")
        if isinstance(summary, str) and summary.strip():
            blocks.append(f"<p><strong>摘要：</strong>{_esc(summary.strip())}</p>")
        if isinstance(details, str) and details.strip():
            blocks.append(render_markdown(details, heading_offset=3))

    headline = content.get("headline")
    summary = content.get("summary")
    if isinstance(headline, str) and headline.strip():
        blocks.append(f"<p><strong>标题：</strong>{_esc(headline.strip())}</p>")
    elif isinstance(summary, str) and summary.strip():
        blocks.append(f"<p><strong>摘要：</strong>{_esc(summary.strip())}</p>")

    body = content.get("body")
    body_dict = body if isinstance(body, dict) else {}

    scenarios = body_dict.get("scenarios")
    if isinstance(scenarios, list):
        items: list[str] = []
        for scenario in scenarios:
            if not isinstance(scenario, dict):
                continue
            label = scenario.get("label") or scenario.get("scenario_id") or "情景"
            trigger = "、".join(_text_items(scenario.get("trigger_conditions")))
            expected = scenario.get("expected_path")
            invalidator = scenario.get("invalidator")
            parts = [f"<strong>{_esc(label)}</strong>"]
            if trigger:
                parts.append(f"触发：{_esc(trigger)}")
            if isinstance(expected, str) and expected.strip():
                parts.append(f"路径：{_esc(expected.strip())}")
            if isinstance(invalidator, str) and invalidator.strip():
                parts.append(f"失效：{_esc(invalidator.strip())}")
            items.append("<li>" + "；".join(parts) + "</li>")
        if items:
            blocks.append("<h4>情景</h4><ul>" + "".join(items) + "</ul>")

    risks = content.get("risk_flags")
    if not isinstance(risks, list):
        risks = body_dict.get("risk_flags")
    risk_items = _text_items(risks)
    if risk_items:
        blocks.append(
            "<h4>风险</h4>"
            + "<ul>"
            + "".join(f"<li>{_esc(item)}</li>" for item in risk_items)
            + "</ul>"
        )

    insufficient = _text_items(body_dict.get("insufficient_evidence"))
    if insufficient:
        blocks.append(
            "<h4>证据不足</h4>"
            + "<ul>"
            + "".join(f"<li>{_esc(item)}</li>" for item in insufficient)
            + "</ul>"
        )

    event_ids = _text_items(body_dict.get("key_event_ids"))
    if event_ids:
        blocks.append(f'<p class="bf-meta">关键事件：{len(event_ids)} 条</p>')

    return "\n".join(blocks) if blocks else None


def _extract_side(raw: object) -> dict[str, object]:
    """宽松提取单侧（baseline/candidate），兼容旧归档缺字段。"""
    side = raw if isinstance(raw, dict) else {}
    content = side.get("content", side.get("output", side.get("markdown")))
    content_type = side.get("content_type")
    if content_type is None:
        # 旧归档没有 content_type：按现有字段推断
        if "markdown" in side:
            content_type = "markdown"
        elif "output" in side:
            content_type = "briefing_v1"
        else:
            content_type = "json"
    rendered_html: str | None = None
    if content_type == "markdown":
        # 新信封（review）把正文放在 content.markdown，trace 等其他字段并列；
        # 只渲染正文，避免整块 dict 退化成 JSON 原文。
        markdown = (
            content
            if isinstance(content, str)
            else content.get("markdown")
            if isinstance(content, dict)
            else None
        )
        if isinstance(markdown, str) and markdown.strip():
            rendered_html = render_markdown(markdown, heading_offset=3)
    elif content_type == "briefing_v1" and isinstance(content, dict):
        rendered_html = _render_briefing(content)
    return {
        "variant": side.get("variant", ""),
        "content_type": content_type,
        "content": content,
        "html": rendered_html,
        "status": side.get("status"),
    }


def _is_world_model_profile(value: object) -> bool:
    text = str(value or "")
    return text in _WORLD_FEATURES or text.startswith("world_")


def _extract_envelope(
    raw: object, *, profile_hint: str = "", date_hint: str = ""
) -> dict[str, object] | None:
    """宽松提取一个影子归档为对比条目；非 dict 或缺关键字段返回 None。"""
    if not isinstance(raw, dict):
        return None
    baseline = raw.get("baseline")
    candidate = raw.get("candidate")
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        return None
    feature_id = (
        raw.get("feature_id") or raw.get("profile") or raw.get("report_type") or profile_hint or ""
    )
    # rhythm_master 归档沿用卡片的 target_date（无 report_date），需兜底否则整类被丢弃。
    report_date = raw.get("report_date") or raw.get("target_date") or date_hint or ""
    if not feature_id or not report_date:
        return None
    entry: dict[str, object] = {
        "feature_id": str(feature_id),
        "report_date": str(report_date),
        "slot": raw.get("slot"),
        "run_id": str(raw.get("run_id", "")),
        "profile": str(raw.get("profile") or profile_hint or ""),
        "as_of": raw.get("as_of"),
        "baseline": _extract_side(baseline),
        "candidate": _extract_side(candidate),
        "token": raw.get("token"),
        "timings": raw.get("timings"),
        "evidence_count": raw.get("evidence_count"),
        "comparison": raw.get("comparison"),
    }
    if profile_hint and _is_world_model_profile(profile_hint):
        entry["archive_profile"] = profile_hint
    return entry


def _is_world_model_entry(
    raw: object, *, directory_hints: tuple[str, ...] = ()
) -> bool:
    """判断条目是否属于世界模型批次（兼容旧归档匿名标记、世界模型字段与目录归属）。"""
    if not isinstance(raw, dict):
        return False
    if raw.get("anonymous") is True or raw.get("is_anonymous") is True:
        return True
    for hint in directory_hints:
        if _is_world_model_profile(hint):
            return True
    for key in ("feature_id", "profile", "report_type", "archive_profile"):
        if _is_world_model_profile(raw.get(key)):
            return True
    for key in ("baseline", "candidate", "side_x", "side_y"):
        side = raw.get(key)
        if not isinstance(side, dict):
            continue
        if side.get("anonymous") is True:
            return True
        variant = str(side.get("variant") or "")
        if "匿名输出" in variant:
            return True
    return False


def _is_m4_market_insight_entry(entry: dict[str, object]) -> bool:
    """仅 M4 市场洞见适用 16:00 严格 PIT 校正；节奏盘前回放等其他世界模型子类不动。"""
    return any(
        str(entry.get(key) or "") == "world_market_insight"
        for key in ("feature_id", "profile", "archive_profile")
    )


def _parse_aware_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _m4_strict_pit_verified(entry: dict[str, object], comparison: dict[str, object]) -> bool:
    """M4 市场洞见保留 strict 的条件。

    需同时满足：验收未失败；data_cutoff 带时区且与交易日一致且不晚于 16:00；
    同版本有效凭证；state/payload 两表均已算出（时间合法且同交易日），
    随后实际读到（readable_at >= 两表 computed_at），且读取不晚于 16:00 截止。
    """
    for acceptance_key in ("strict_pit_1600", "strict_pit_acceptance", "strict_acceptance"):
        acceptance = comparison.get(acceptance_key)
        if isinstance(acceptance, dict):
            status = str(acceptance.get("status") or "").strip().lower()
            if status and status != "passed":
                return False
    report_date = str(entry.get("report_date") or "")
    cutoff = _parse_aware_datetime(comparison.get("data_cutoff"))
    if cutoff is None:
        return False
    cutoff_sh = cutoff.astimezone(_SHANGHAI)
    if cutoff_sh.date().isoformat() != report_date:
        return False
    if cutoff_sh.time() > _STRICT_PIT_CUTOFF:
        return False
    archive_admission = comparison.get("archive_admission")
    admission = archive_admission if isinstance(archive_admission, dict) else {}
    row_version_id = str(
        comparison.get("row_version_id") or admission.get("row_version_id") or ""
    )
    # 行版本的 # 后缀绑定实际计算时间，不能借用旧版本的可读凭证。
    prefix, _, timestamp = row_version_id.rpartition("#")
    expected = f"state_daily_row:{report_date}@"
    version_at = _parse_aware_datetime(timestamp)
    if not prefix.startswith(expected) or not prefix[len(expected):] or version_at is None:
        return False
    for record in (comparison, admission):
        for key in ("row_version_id", "payload_row_version_id"):
            if record.get(key) and record[key] != row_version_id:
                return False
        if record.get("same_row_version", True) is not True:
            return False
    payload_rv = str(
        comparison.get("payload_row_version_id")
        or admission.get("payload_row_version_id")
        or ""
    )
    if payload_rv and payload_rv != row_version_id:
        return False
    same_version = bool(payload_rv and payload_rv == row_version_id)
    if admission.get("same_row_version") is True:
        admitted_rv = str(admission.get("row_version_id") or "")
        if admitted_rv and admitted_rv != row_version_id:
            return False
        same_version = True
    if not same_version:
        return False

    proof_candidates: list[dict[str, object]] = []
    for key in ("readability_proof_1600", "readability_proof", "readability_proof_1900"):
        proof = comparison.get(key)
        if isinstance(proof, dict):
            proof_candidates.append(proof)
    for proof in proof_candidates:
        if proof.get("valid", True) is not True:
            continue
        if str(proof.get("row_version_id") or "") != row_version_id:
            continue
        proof_cutoff = proof.get("cutoff")
        if proof_cutoff is not None:
            if not isinstance(proof_cutoff, str):
                continue
            try:
                proof_cutoff_time = time.fromisoformat(proof_cutoff.strip())
            except ValueError:
                continue
            if proof_cutoff_time.tzinfo is not None or proof_cutoff_time > _STRICT_PIT_CUTOFF:
                continue
        readable_at = _parse_aware_datetime(proof.get("readable_at"))
        state_at = _parse_aware_datetime(
            proof.get("state_computed_at")
            or admission.get("state_computed_at")
            or comparison.get("state_computed_at")
        )
        payload_at = _parse_aware_datetime(
            proof.get("payload_computed_at")
            or admission.get("payload_computed_at")
            or comparison.get("payload_computed_at")
        )
        if readable_at is None or state_at is None or payload_at is None:
            continue
        if state_at != version_at or any(
            key in source and _parse_aware_datetime(source[key]) != expected_at
            for source in (comparison, admission)
            for key, expected_at in (
                ("state_computed_at", state_at), ("payload_computed_at", payload_at)
            )
        ):
            continue
        if proof_cutoff is not None and readable_at.astimezone(_SHANGHAI).time() > proof_cutoff_time:
            continue
        readable_sh = readable_at.astimezone(_SHANGHAI)
        state_sh = state_at.astimezone(_SHANGHAI)
        payload_sh = payload_at.astimezone(_SHANGHAI)
        # 同交易日：读取日与两表算出日均须匹配报告交易日
        if (
            readable_sh.date().isoformat() != report_date
            or state_sh.date().isoformat() != report_date
            or payload_sh.date().isoformat() != report_date
        ):
            continue
        # 两表均已算出 → 随后实际读到 → 读取不晚于 16:00 截止
        if state_sh > readable_sh or payload_sh > readable_sh:
            continue
        if readable_sh > cutoff_sh:
            continue
        return True
    return False


def _sanitize_legacy_world_entry(entry: dict[str, object]) -> dict[str, object]:
    """旧 19:00 归档误标 strict：仅显示层降级为事后重建，不改写冻结原件。"""
    if not _is_world_model_entry(entry):
        return entry
    # 16:00 校正仅针对 M4 市场洞见；合法节奏盘前回放等其他世界模型条目保持原标签
    if not _is_m4_market_insight_entry(entry):
        return entry
    comparison = entry.get("comparison")
    if not isinstance(comparison, dict):
        # 旧条目缺 comparison 时仍须清理正文旧标签并保证渲染不崩
        comparison = {}
        entry["comparison"] = comparison
    sample_kind = str(comparison.get("sample_kind") or "")
    verified_strict = sample_kind in ("strict", "strict_pit") and _m4_strict_pit_verified(
        entry, comparison
    )
    side_keys = ("baseline", "candidate", "side_x", "side_y")
    has_old_label = False
    for key in side_keys:
        side = entry.get(key)
        if not isinstance(side, dict):
            continue
        content = side.get("content")
        text = content if isinstance(content, str) else (
            content.get("markdown") if isinstance(content, dict) else ""
        )
        if isinstance(text, str) and _STRICT_PIT_LABEL in text:
            has_old_label = True
        if isinstance(side.get("html"), str) and _STRICT_PIT_LABEL in side["html"]:
            has_old_label = True
    if verified_strict:
        return entry
    # 原始准入模式保留在归档专属字段，避免旧指标被理解成严格 PIT 结论。
    if comparison.get("admission") in ("strict", "strict_pit"):
        comparison["archive_admission_mode"] = comparison.pop("admission")
    if sample_kind in ("strict", "strict_pit") or has_old_label or comparison.get("strict_pair") is True:
        comparison["sample_kind"] = "reconstructed_post_hoc"
        comparison["strict_pair"] = False
    for key in side_keys:
        side = entry.get(key)
        if not isinstance(side, dict):
            continue
        content = side.get("content")
        if isinstance(content, str):
            side["content"] = content.replace(_STRICT_PIT_LABEL, _RECONSTRUCTED_LABEL)
        elif isinstance(content, dict) and isinstance(content.get("markdown"), str):
            content["markdown"] = content["markdown"].replace(
                _STRICT_PIT_LABEL, _RECONSTRUCTED_LABEL
            )
        if isinstance(side.get("html"), str):
            side["html"] = side["html"].replace(_STRICT_PIT_LABEL, _RECONSTRUCTED_LABEL)
    return entry


def _scan_runs(
    runs_dir: Path, *, exclude_world: bool = False
) -> list[dict[str, object]]:
    """扫描 ``<runs_dir>/<date>/<profile>/*.json``，按报告日 + 归档时间倒序。"""
    if not runs_dir.is_dir():
        return []
    items: list[tuple[tuple[str, str, float, str], dict[str, object]]] = []
    for date_dir in sorted(runs_dir.iterdir()):
        if not date_dir.is_dir():
            continue
        for profile_dir in sorted(date_dir.iterdir()):
            if not profile_dir.is_dir():
                continue
            directory_hints = (date_dir.name, profile_dir.name)
            for f in sorted(profile_dir.glob("*.json")):
                try:
                    raw = json.loads(f.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                # 旧归档在提取前先检查匿名标记/世界模型归属/目录归属，避免双侧正文进入锁分前共享页
                if exclude_world and _is_world_model_entry(raw, directory_hints=directory_hints):
                    continue
                env = _extract_envelope(
                    raw, profile_hint=profile_dir.name, date_hint=date_dir.name
                )
                if env is not None:
                    try:
                        mtime = f.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    key = (str(env["report_date"]), str(env["feature_id"]), mtime, f.name)
                    items.append((key, env))
    # 日期倒序（新在前），同日同 feature 按归档 mtime 倒序：run_id 不含时间，
    # 用文件名排会把旧失败卡排到最前，容易被误读成「今天没报告」。
    items.sort(key=lambda kv: kv[0], reverse=True)
    return [env for _, env in items]


def refresh_shadow_console(
    *,
    runs_dir: Path | None = None,
    out_path: Path | None = None,
    m4_archive_root: Path | None = None,
    formal_results_dirs: Sequence[Path] | None = None,
    m4_private_root: Path | None = None,
    scoring_locked: bool | None = None,
    unblind_confirmed: bool | None = None,
) -> Path:
    """扫描 RunArchive 目录与 M4 manifest 并重生成评测台 HTML，返回输出路径。

    Args:
        runs_dir: 归档根；None 时用仓库根 ``docs/agent-outputs/runs``。
        out_path: 输出文件；None 时输出到仓库根 ``docs/统一报告对比评测台.html``。
        m4_archive_root: M4 共享归档根；None 时读 ``AISTOCK_M4_ARCHIVE_ROOT``。
        formal_results_dirs: formal 打包结果目录；None 时读 ``AISTOCK_M4_FORMAL_ROOT``。
        m4_private_root: 兼容保留参数；锁分前共享页不再读取私有区或展示匿名 X/Y 正文。

    幂等；扫描到空目录或坏 manifest 时也生成页面（坏记录展示解析错误，不报错）。
    """
    root = runs_dir if runs_dir is not None else project_root() / DEFAULT_RUNS_DIR
    out = out_path if out_path is not None else project_root() / "docs" / CONSOLE_FILENAME

    label_json = json.dumps(CONTENT_LABEL, ensure_ascii=False)

    m4_root = resolve_m4_archive_root(m4_archive_root)
    formal_roots = resolve_m4_formal_roots(formal_results_dirs)
    try:
        m4_data = scan_m4_manifests(m4_root)
    except OSError as exc:
        m4_data = [{"parse_error": f"scan_failed: {exc}", "trade_date": ""}]
    try:
        formal_data = scan_formal_packages(formal_roots)
    except OSError:
        formal_data = []
    selected_formal = select_formal_packages_per_day(formal_data)
    m4_stats = compute_m4_stats(m4_data, formal_data)

    requested_locked = (
        scoring_locked
        if scoring_locked is not None
        else env_flag_enabled("AISTOCK_M4_SCORING_LOCKED")
    )
    requested_unblind = (
        unblind_confirmed
        if unblind_confirmed is not None
        else env_flag_enabled("AISTOCK_M4_UNBLIND_CONFIRMED")
    )
    stage = scoring_state(
        formal_data,
        scoring_locked=requested_locked,
        unblind_confirmed=requested_unblind,
    )
    named_visible = bool(stage["named_comparison_visible"])
    locked = not named_visible
    data = _scan_runs(root, exclude_world=locked)

    if locked:
        # 锁分前共享页：仅展示本批采集、准入与进度；
        # X/Y 正文、来源提示、内部 claim ID 与样本口径标签一律不进入公开 HTML。
        # 19:00 归档准入仅表示可归档进入评审，不等同于 16:00 严格 PIT。
        manifest_by_key: dict[tuple[str, str, str], dict[str, object]] = {}
        for m in m4_data:
            key = (
                str(m.get("trade_date") or ""),
                str(m.get("state_row_version") or ""),
                str(m.get("payload_computed_at") or ""),
            )
            prev = manifest_by_key.get(key)
            if prev is None or (
                m.get("capture_status") == "captured"
                and m.get("admission_status") == "qualified"
                and not (
                    prev.get("capture_status") == "captured"
                    and prev.get("admission_status") == "qualified"
                )
            ):
                manifest_by_key[key] = m
        locked_rows: list[dict[str, object]] = []
        for pkg in selected_formal:
            key = (
                str(pkg.get("trade_date") or ""),
                str(pkg.get("state_row_version") or ""),
                str(pkg.get("payload_computed_at") or ""),
            )
            matched = manifest_by_key.get(key)
            locked_rows.append(
                {
                    "trade_date": key[0],
                    "capture_status": (matched or {}).get("capture_status", "captured"),
                    "admission_status": (matched or {}).get("admission_status", "qualified"),
                    "read_at": (matched or {}).get("read_at", ""),
                }
            )
        display_m4_data = locked_rows
        public_data = [item for item in data if not _is_world_model_entry(item)]
        display_stats: dict[str, object] = {
            "locked": True,
            "formal_count": m4_stats["formal_count"],
            "formal_day_count": m4_stats["formal_count"],
            **stage,
        }
        display_formal_data: list[dict[str, object]] = []
    else:
        display_m4_data = m4_data
        # 发布门禁打开后仍对旧 19:00 误标 strict 的冻结条目做显示层降级（不改原文件）
        public_data = [_sanitize_legacy_world_entry(item) for item in data]
        display_stats = {**m4_stats, "locked": False, **stage}
        display_formal_data = selected_formal

    html = (
        _HTML_TEMPLATE.replace("/*__DATA__*/[]", json.dumps(public_data, ensure_ascii=False))
        .replace("/*__LABEL__*/{}", label_json)
        .replace("/*__M4_DATA__*/[]", json.dumps(display_m4_data, ensure_ascii=False))
        .replace("/*__M4_STATS__*/{}", json.dumps(display_stats, ensure_ascii=False))
        .replace("/*__FORMAL_DATA__*/[]", json.dumps(display_formal_data, ensure_ascii=False))
        .replace("/*__M4_LOCKED__*/false", "true" if locked else "false")
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


def _console_generated_at_note() -> str:
    """供 HTML 页脚使用（当前模板未内嵌，保留便于扩展）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")
