"""把 batch-flows.yaml 渲染成可直接打开的单文件 HTML（图片内嵌）。

用法：
    python scripts/render_batch_flows_html.py

产出：``docs/architecture/batch-flows.html``
- 每条链路一个 Mermaid 图，经 mermaid.ink 渲染后以 data URI 内嵌；
- 不依赖浏览器联网/插件，双击即可看；
- 渲染失败时退回展示 Mermaid 源码，不阻断整体输出。
"""

from __future__ import annotations

import base64
import html
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from batch_flows import _label, _node_id, load_manifest  # noqa: E402

OUT = ROOT / "docs" / "architecture" / "batch-flows.html"


def flow_mermaid(flow: dict) -> str:
    lines = ["flowchart LR"]
    for node in flow.get("nodes", []):
        lines.append(f'  {_node_id(node["id"])}["{_label(node["label"])}"]')
    for src, dst in flow.get("edges", []):
        lines.append(f"  {_node_id(src)} --> {_node_id(dst)}")
    return "\n".join(lines)


def render_data_uri(mmd: str) -> str | None:
    encoded = base64.urlsafe_b64encode(mmd.encode("utf-8")).decode("ascii").rstrip("=")
    try:
        resp = httpx.get(f"https://mermaid.ink/img/{encoded}", timeout=60)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        print(f"  渲染失败：{exc}")
        return None
    mime = (resp.headers.get("content-type") or "image/jpeg").split(";")[0]
    return f"data:{mime};base64,{base64.b64encode(resp.content).decode('ascii')}"


def htable(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{html.escape(str(c))}</td>" for c in row)
        body.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def main() -> int:
    data = load_manifest()
    flows = data.get("flows", [])
    jobs = data.get("cron_jobs", [])
    channels = data.get("event_channels", [])
    triggers = data.get("manual_triggers", [])

    flow_sections = []
    for idx, flow in enumerate(flows, 1):
        mmd = flow_mermaid(flow)
        print(f"[{idx}/{len(flows)}] {flow.get('label', flow['id'])}")
        uri = render_data_uri(mmd)
        if uri:
            visual = f'<img alt="{html.escape(flow.get("label", ""))}" src="{uri}">'
        else:
            visual = (
                '<p class="warn">图片渲染失败（mermaid.ink 不可用），请把下面源码粘贴到 mermaid.live 查看。</p>'
                f"<pre>{html.escape(mmd)}</pre>"
            )
        notes = f'<p class="notes">{html.escape(flow.get("notes", ""))}</p>' if flow.get("notes") else ""
        flow_sections.append(
            f"""
            <section class="flow">
              <h2>{idx}. {html.escape(flow.get("label", flow["id"]))}</h2>
              {notes}
              <div class="figure">{visual}</div>
              <details><summary>Mermaid 源码</summary><pre>{html.escape(mmd)}</pre></details>
            </section>
            """
        )

    jobs_table = htable(
        ["job id", "cron", "入口", "workers", "flow", "条件"],
        [
            [
                job["id"],
                job.get("cron", ""),
                job.get("entry", ""),
                ", ".join(job.get("workers", [])),
                job.get("flow", ""),
                job.get("conditional", "-"),
            ]
            for job in jobs
        ],
    )
    channels_table = htable(
        ["channel", "producer", "consumers", "group", "next"],
        [
            [
                item["channel"],
                item.get("producer", ""),
                ", ".join(item.get("consumers", [])),
                item.get("group", ""),
                ", ".join(item.get("next", [])) or "-",
            ]
            for item in channels
        ],
    )
    triggers_table = htable(
        ["route", "entry", "workers"],
        [
            [item["route"], item["entry"], ", ".join(item.get("workers", []))]
            for item in triggers
        ],
    )

    roadmap = data.get("roadmap", [])
    roadmap_html = ""
    if roadmap:
        blocks = []
        for item in roadmap:
            prereq = "".join(f"<li>{html.escape(p)}</li>" for p in item.get("prerequisites", []))
            risks = "".join(f"<li>{html.escape(r)}</li>" for r in item.get("risks", []))
            blocks.append(
                f"""
                <div class="roadmap">
                  <h3>{html.escape(item.get("id", ""))}. {html.escape(item.get("title", ""))}</h3>
                  <p><b>状态：</b>{html.escape(item.get("status", ""))}</p>
                  <p><b>范围：</b>{html.escape(", ".join(item.get("scope", [])))}</p>
                  <p><b>做法：</b>{html.escape(item.get("approach", "").strip())}</p>
                  <p><b>前置：</b></p><ul>{prereq}</ul>
                  <p><b>风险：</b></p><ul>{risks}</ul>
                </div>
                """
            )
        roadmap_html = "<section><h2>后续演进</h2>" + "".join(blocks) + "</section>"

    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>批处理链路图 · aistock</title>
<style>
  :root {{ --ink:#1f2328; --muted:#57606a; --line:#d0d7de; --bg:#ffffff; --soft:#f6f8fa; --accent:#0969da; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:32px; background:var(--bg); color:var(--ink);
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif; line-height:1.6; }}
  h1 {{ font-size:28px; margin:0 0 8px; }}
  h2 {{ font-size:20px; margin:32px 0 12px; padding-bottom:6px; border-bottom:1px solid var(--line); }}
  .sub {{ color:var(--muted); margin:0 0 24px; }}
  .stats {{ display:flex; gap:16px; flex-wrap:wrap; margin:20px 0 8px; }}
  .stat {{ border:1px solid var(--line); border-radius:8px; padding:10px 16px; background:var(--soft); }}
  .stat b {{ display:block; font-size:22px; }}
  section.flow {{ margin:32px 0 44px; }}
  .notes {{ color:var(--muted); margin:6px 0 14px; }}
  .figure {{ border:1px solid var(--line); border-radius:10px; padding:16px; background:#fff; overflow:auto; }}
  .figure img {{ max-width:100%; height:auto; display:block; margin:0 auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; margin:12px 0 24px; }}
  th,td {{ border:1px solid var(--line); padding:6px 8px; text-align:left; vertical-align:top; }}
  th {{ background:var(--soft); }}
  code {{ background:var(--soft); padding:1px 5px; border-radius:4px; font-size:12px; }}
  pre {{ background:var(--soft); padding:12px; border-radius:8px; overflow:auto; font-size:12px; }}
  details {{ margin-top:10px; }}
  summary {{ cursor:pointer; color:var(--accent); }}
  .warn {{ color:#9a6700; }}
  .roadmap {{ border:1px solid var(--line); border-radius:10px; padding:16px; margin:16px 0; background:var(--soft); }}
  a {{ color:var(--accent); }}
</style>
</head>
<body>
  <h1>批处理链路图</h1>
  <p class="sub">真源：<code>docs/architecture/batch-flows.yaml</code>　生成：<code>scripts/render_batch_flows_html.py</code>　更新：{html.escape(str(data.get("updated_at", "")))}</p>
  <div class="stats">
    <div class="stat"><b>{len(jobs)}</b>Cron 任务</div>
    <div class="stat"><b>{len(channels)}</b>EventBus 通道</div>
    <div class="stat"><b>{len(triggers)}</b>手动 Trigger</div>
    <div class="stat"><b>{len(flows)}</b>链路图</div>
  </div>
  <section>
    <h2>链路图</h2>
    {''.join(flow_sections)}
  </section>
  <section>
    <h2>Cron 任务</h2>
    {jobs_table}
  </section>
  <section>
    <h2>EventBus 通道</h2>
    {channels_table}
  </section>
  <section>
    <h2>手动 Trigger</h2>
    {triggers_table}
  </section>
  {roadmap_html}
</body>
</html>
"""
    OUT.write_text(page, encoding="utf-8")
    print(f"已生成 {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
