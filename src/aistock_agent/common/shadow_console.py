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

import hashlib
import html
import json
import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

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
      <span class="name">M4 归档（采集 / 准入 / 正式打包）</span>
      <span class="meta">formal 打包成功结果才计入正式样本；qualified 仅表示可进入正式打包</span>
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
    h += '<div class="meta" style="margin-bottom:8px">锁分前共享页仅展示正式样本的采集与准入状态与匿名 X/Y 报告对照；A/B 映射、答案与具名来源对照保存在私有区。</div>';
    if(M4_DATA.length){
      h += '<table class="m4-table"><thead><tr><th>交易日</th><th>采集状态</th><th>准入状态</th><th>读取时刻</th></tr></thead><tbody>';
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
  if(d.anonymous){
    return '<div class="card" data-q="'+esc((d.feature_id+' '+d.report_date+' '+d.run_id+' '+d.profile).toLowerCase())+'" data-feature="'+esc(d.feature_id)+'">'
      + '<div class="card-head">'
      +   '<span class="name">'+esc(d.feature_id)+'</span>'
      +   '<span class="meta">'+esc(d.report_date)+'</span>'
      +   '<span class="badge b-recon">匿名 A/B · 未揭盲</span>'
      +   sampleKindBadge(d)
      +   '<span class="meta">'+esc(d.profile)+'</span>'
      +   '<span class="meta" style="margin-left:auto">'+esc(d.run_id)+'</span>'
      + '</div>'
      + '<div class="cols">'
      +   '<div class="col"><h3>匿名输出 X</h3>'+renderSide(d.side_x)+'</div>'
      +   '<div class="col"><h3>匿名输出 Y</h3>'+renderSide(d.side_y)+'</div>'
      + '</div>'
      + '<div class="diff"><h4>说明</h4><pre>盲测匿名对照：X/Y 顺序按样本随机；A/B 映射、答案与具名来源保存在私有区，不在共享页展示。</pre></div>'
      + '</div>';
  }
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
      +'<div class="stat"><div class="k">匿名 A/B 对照</div><div class="v">'+DATA.filter(d=>d.anonymous).length+'</div></div>'
      +'<div class="stat"><div class="k">对比总数</div><div class="v">'+DATA.length+'</div></div>';
  } else {
  document.getElementById('stats').innerHTML =
    '<div class="stat"><div class="k">可准入样本数</div><div class="v">'+(M4_STATS.admissible_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">正式样本数（独立交易日）</div><div class="v">'+(M4_STATS.formal_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">M4 归档记录</div><div class="v">'+(M4_STATS.manifest_count||0)+'</div></div>'
    +'<div class="stat"><div class="k">对比总数</div><div class="v">'+DATA.length+'</div></div>'
    +'<div class="stat"><div class="k">当前显示</div><div class="v">'+list.length+'</div></div>'
    +'<div class="stat"><div class="k">feature 数</div><div class="v">'+new Set(DATA.map(d=>d.feature_id)).size+'</div></div>';
  }
  document.getElementById('list').innerHTML = list.length ? list.map(renderCard).join('') : '<div class="empty">无匹配（可能 runs 目录尚无影子归档）</div>';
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


def _extract_envelope(raw: object) -> dict[str, object] | None:
    """宽松提取一个影子归档为对比条目；非 dict 或缺关键字段返回 None。"""
    if not isinstance(raw, dict):
        return None
    baseline = raw.get("baseline")
    candidate = raw.get("candidate")
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        return None
    feature_id = raw.get("feature_id") or raw.get("profile") or raw.get("report_type") or ""
    # rhythm_master 归档沿用卡片的 target_date（无 report_date），需兜底否则整类被丢弃。
    report_date = raw.get("report_date") or raw.get("target_date") or ""
    if not feature_id or not report_date:
        return None
    return {
        "feature_id": str(feature_id),
        "report_date": str(report_date),
        "slot": raw.get("slot"),
        "run_id": str(raw.get("run_id", "")),
        "profile": str(raw.get("profile", "")),
        "as_of": raw.get("as_of"),
        "baseline": _extract_side(baseline),
        "candidate": _extract_side(candidate),
        "token": raw.get("token"),
        "timings": raw.get("timings"),
        "evidence_count": raw.get("evidence_count"),
        "comparison": raw.get("comparison"),
    }


def _scan_runs(runs_dir: Path) -> list[dict[str, object]]:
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
            for f in sorted(profile_dir.glob("*.json")):
                try:
                    raw = json.loads(f.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                env = _extract_envelope(raw)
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


def _resolve_m4_private_root(explicit: Path | None, archive_root: Path | None) -> Path | None:
    """M4 私有区根：显式参数 > ``AISTOCK_M4_PRIVATE_ROOT`` > 归档根同级的 private/。"""
    if explicit is not None:
        return explicit
    raw = os.environ.get("AISTOCK_M4_PRIVATE_ROOT")
    if raw and raw.strip():
        return Path(raw.strip())
    if archive_root is not None:
        return Path(archive_root).parent / "private"
    return None


def _anonymous_order(private_root: Path, report_date: str, artifact_id: str) -> list[str]:
    """按私有 ab_mapping 还原匿名 X/Y 顺序；缺映射时按样本摘要伪随机排序（不固定旧链为 X）。"""
    sample_id = f"{report_date}:{artifact_id}"
    if artifact_id:
        digest = hashlib.sha1(sample_id.encode()).hexdigest()[:12]
        mapping_file = private_root / digest / "ab_mapping.json"
        try:
            mapping = json.loads(mapping_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            mapping = None
        if isinstance(mapping, dict):
            order = mapping.get("order")
            if (
                isinstance(order, list)
                and len(order) == 2
                and {str(x) for x in order} == {"baseline", "v1_shadow"}
            ):
                return [str(order[0]), str(order[1])]
    seed = hashlib.sha1(sample_id.encode()).hexdigest()[:2]
    return ["baseline", "v1_shadow"] if int(seed, 16) % 2 == 0 else ["v1_shadow", "baseline"]


def _anonymous_world_entry(
    raw: object,
    *,
    date_hint: str,
    profile_hint: str,
    private_root: Path,
) -> dict[str, object] | None:
    """把私有世界模型对照转成匿名 X/Y 条目：不带 baseline/candidate 键、不带映射与私有路径。"""
    if not isinstance(raw, dict):
        return None
    baseline = raw.get("baseline")
    candidate = raw.get("candidate")
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        return None
    feature_id = str(raw.get("feature_id") or profile_hint or "")
    report_date = str(raw.get("report_date") or raw.get("target_date") or date_hint)
    if not feature_id or not report_date:
        return None
    comp = raw.get("comparison")
    comp_dict = comp if isinstance(comp, dict) else {}
    order = _anonymous_order(
        private_root, report_date, str(comp_dict.get("artifact_id") or "")
    )
    source_sides = {"baseline": baseline, "v1_shadow": candidate}
    side_x = _extract_side(source_sides[order[0]])
    side_y = _extract_side(source_sides[order[1]])
    side_x["variant"] = "匿名输出 X"
    side_y["variant"] = "匿名输出 Y"
    comparison: dict[str, object] = {}
    if comp_dict.get("sample_kind"):
        comparison["sample_kind"] = comp_dict.get("sample_kind")
    return {
        "feature_id": feature_id,
        "report_date": report_date,
        "slot": raw.get("slot"),
        "run_id": f"{feature_id}:{report_date}:blind",
        "profile": str(raw.get("profile") or profile_hint or ""),
        "anonymous": True,
        "side_x": side_x,
        "side_y": side_y,
        "comparison": comparison,
    }


def _load_anonymous_world_comparisons(private_root: Path | None) -> list[dict[str, object]]:
    """读取 M4 私有区 comparisons，生成可公开展示的匿名 X/Y 对照（不含映射/答案/路径）。"""
    if private_root is None:
        return []
    base = Path(private_root) / "comparisons"
    if not base.is_dir():
        return []
    items: list[tuple[str, str, dict[str, object]]] = []
    for date_dir in sorted(base.iterdir()):
        if not date_dir.is_dir():
            continue
        for profile_dir in sorted(date_dir.iterdir()):
            if not profile_dir.is_dir():
                continue
            for f in sorted(profile_dir.glob("*.json")):
                try:
                    raw = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                entry = _anonymous_world_entry(
                    raw,
                    date_hint=date_dir.name,
                    profile_hint=profile_dir.name,
                    private_root=Path(private_root),
                )
                if entry is not None:
                    items.append((str(entry["report_date"]), str(entry["run_id"]), entry))
    items.sort(key=lambda kv: (kv[0], kv[1]), reverse=True)
    return [entry for _, _, entry in items]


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
        m4_private_root: M4 私有区根；None 时读 ``AISTOCK_M4_PRIVATE_ROOT`` 或归档根同级 private/。

    幂等；扫描到空目录或坏 manifest 时也生成页面（坏记录展示解析错误，不报错）。
    """
    root = runs_dir if runs_dir is not None else project_root() / DEFAULT_RUNS_DIR
    out = out_path if out_path is not None else project_root() / "docs" / CONSOLE_FILENAME

    data = _scan_runs(root)
    label_json = json.dumps(CONTENT_LABEL, ensure_ascii=False)

    m4_root = resolve_m4_archive_root(m4_archive_root)
    private_root = _resolve_m4_private_root(m4_private_root, m4_root)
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

    if locked:
        # 锁分前共享页：显示正式样本采集/准入状态 + 匿名 X/Y 对照；
        # A/B 映射、答案与具名来源对照仍留私有区不公开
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
        public_data = [
            item
            for item in data
            if str(item.get("feature_id") or "") not in
            {"world_market_insight", "world_rhythm_morning"}
            and not str(item.get("profile") or "").startswith("world_")
        ]
        # 世界金融模型盲测：锁分前仅发布匿名 X/Y 报告，不暴露 baseline/candidate 角色与 A/B 映射
        public_data.extend(_load_anonymous_world_comparisons(private_root))
        public_data.sort(key=lambda item: str(item.get("report_date") or ""), reverse=True)
        display_stats: dict[str, object] = {
            "locked": True,
            "formal_count": m4_stats["formal_count"],
            "formal_day_count": m4_stats["formal_count"],
            **stage,
        }
        display_formal_data: list[dict[str, object]] = []
    else:
        display_m4_data = m4_data
        public_data = data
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
